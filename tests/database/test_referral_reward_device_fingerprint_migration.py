"""Миграция 0141: отпечаток устройства в награждённых реферальных устройствах.

Проверяется тем же способом, что и остальные миграционные тесты репозитория:
модули ревизий загружаются напрямую и исполняются через ``MigrationContext``
на SQLite. Предыдущая ревизия (0140) применяется первой — она и создаёт
таблицу, которую 0141 расширяет: без неё ``0141`` обязана тихо ничего не
делать, и этот случай проверяется отдельно.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Base, ReferralConnectionEvent, ReferralRewardDevice


VERSIONS = Path(__file__).resolve().parents[2] / 'migrations/alembic/versions'
MIGRATION = VERSIONS / '0141_referral_reward_device_fingerprint.py'
PREVIOUS = VERSIONS / '0140_add_referral_connection_bonus.py'

DEVICES = 'referral_reward_devices'

FINGERPRINT_COLUMNS = {'request_ip', 'platform', 'device_model', 'os_version', 'user_agent'}
FINGERPRINT_INDEXES = {
    'ix_referral_reward_devices_referrer_fingerprint',
    'ix_referral_reward_devices_referrer_ip',
}
# Индексы ревизии 0140: 0141 не имеет права их ни удалять, ни пересоздавать.
PREVIOUS_INDEXES = {
    'uq_referral_reward_devices_referee_hwid_source',
    'ix_referral_reward_devices_referrer_hwid',
    'ix_referral_reward_devices_hwid_created',
}


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_migration():
    return _load(MIGRATION, 'migration_0141')


def _load_previous():
    return _load(PREVIOUS, 'migration_0140')


def _run(engine, module, direction: str) -> None:
    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            getattr(module, direction)()


def _create_users_table(engine) -> None:
    """Минимальная users: на неё смотрят оба FK ``referral_reward_devices``."""
    with engine.begin() as conn:
        conn.execute(sa.text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))


def _create_schema_at_0140(engine) -> None:
    """Схема «до 0141»: users + таблицы бонуса за подключение в редакции 0140."""
    _create_users_table(engine)
    _run(engine, _load_previous(), 'upgrade')


def _run_upgrade(engine) -> None:
    _run(engine, _load_migration(), 'upgrade')


def _run_downgrade(engine) -> None:
    _run(engine, _load_migration(), 'downgrade')


def _index_names(inspector, table: str) -> set[str]:
    return {index['name'] or '' for index in inspector.get_indexes(table)}


def _column_names(inspector, table: str) -> set[str]:
    return {column['name'] for column in inspector.get_columns(table)}


def _engine():
    return sa.create_engine('sqlite:///:memory:')


def test_migration_0141_is_chained_after_0140() -> None:
    migration = _load_migration()
    assert migration.revision == '0141'
    assert migration.down_revision == '0140'


def test_upgrade_adds_fingerprint_columns_and_indexes() -> None:
    engine = _engine()
    try:
        _create_schema_at_0140(engine)
        assert FINGERPRINT_COLUMNS.isdisjoint(_column_names(sa.inspect(engine), DEVICES))

        _run_upgrade(engine)

        inspector = sa.inspect(engine)
        assert _column_names(inspector, DEVICES) >= FINGERPRINT_COLUMNS
        names = _index_names(inspector, DEVICES)
        assert names >= FINGERPRINT_INDEXES
        # Существующие индексы, включая UNIQUE пары (referee_id, hwid, source),
        # остаются нетронутыми: новые колонки ничего не переопределяют.
        assert names >= PREVIOUS_INDEXES
    finally:
        engine.dispose()


def test_fingerprint_columns_are_nullable() -> None:
    """Строки бонуса за первую покупку их не заполняют — NULL обязателен."""
    engine = _engine()
    try:
        _create_schema_at_0140(engine)
        _run_upgrade(engine)

        columns = {column['name']: column for column in sa.inspect(engine).get_columns(DEVICES)}
        for name in FINGERPRINT_COLUMNS:
            assert columns[name]['nullable'] is True, name
    finally:
        engine.dispose()


def test_downgrade_removes_columns_and_indexes() -> None:
    engine = _engine()
    try:
        _create_schema_at_0140(engine)
        _run_upgrade(engine)

        _run_downgrade(engine)

        inspector = sa.inspect(engine)
        assert FINGERPRINT_COLUMNS.isdisjoint(_column_names(inspector, DEVICES))
        names = _index_names(inspector, DEVICES)
        assert FINGERPRINT_INDEXES.isdisjoint(names)
        # Таблица и индексы 0140 остаются: откат 0141 не трогает соседнюю ревизию.
        assert names >= PREVIOUS_INDEXES
    finally:
        engine.dispose()


def test_upgrade_is_a_no_op_without_the_devices_table() -> None:
    """Оборванная установка: таблицы нет — миграция не должна падать."""
    engine = _engine()
    try:
        _create_users_table(engine)

        _run_upgrade(engine)

        assert DEVICES not in set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_upgrade_is_idempotent_on_a_fresh_install() -> None:
    """``create_all`` уже создал колонки и индексы — миграция только пропускает их."""
    engine = _engine()
    try:
        _create_users_table(engine)
        Base.metadata.create_all(
            engine,
            tables=[ReferralConnectionEvent.__table__, ReferralRewardDevice.__table__],
            checkfirst=True,
        )
        before = _index_names(sa.inspect(engine), DEVICES)

        _run_upgrade(engine)

        inspector = sa.inspect(engine)
        assert _column_names(inspector, DEVICES) >= FINGERPRINT_COLUMNS
        assert _index_names(inspector, DEVICES) == before
    finally:
        engine.dispose()


def test_upgraded_schema_matches_fresh_install(tmp_path) -> None:
    fresh = sa.create_engine(f'sqlite:///{tmp_path / "fresh.db"}')
    upgraded = sa.create_engine(f'sqlite:///{tmp_path / "upgraded.db"}')
    try:
        _create_users_table(fresh)
        Base.metadata.create_all(
            fresh,
            tables=[ReferralConnectionEvent.__table__, ReferralRewardDevice.__table__],
            checkfirst=True,
        )

        _create_schema_at_0140(upgraded)
        _run_upgrade(upgraded)

        fresh_inspector = sa.inspect(fresh)
        upgraded_inspector = sa.inspect(upgraded)

        assert _column_names(fresh_inspector, DEVICES) == _column_names(upgraded_inspector, DEVICES)
        fresh_indexes = _index_names(fresh_inspector, DEVICES)
        assert fresh_indexes == _index_names(upgraded_inspector, DEVICES)
        assert fresh_indexes == PREVIOUS_INDEXES | FINGERPRINT_INDEXES
    finally:
        fresh.dispose()
        upgraded.dispose()
