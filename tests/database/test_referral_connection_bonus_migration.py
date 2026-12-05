"""Миграция 0140: таблицы бонуса за подключение — upgrade, downgrade, паритет.

Проверяется тем же способом, что и остальные миграционные тесты репозитория:
модуль ревизии загружается напрямую и исполняется через ``MigrationContext``
на SQLite. Состав колонок и индексов от диалекта не зависит, поэтому паритет
«свежая установка = обновлённая» проверяется здесь же.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Base, ReferralConnectionEvent, ReferralRewardDevice


VERSIONS = Path(__file__).resolve().parents[2] / 'migrations/alembic/versions'
MIGRATION = VERSIONS / '0140_add_referral_connection_bonus.py'
# Паритет «свежая установка = обновлённая» имеет смысл только на голове цепи:
# последующие ревизии расширяют ту же таблицу, и метаданные модели описывают
# именно голову. Список пополняется при появлении новой ревизии над 0140.
LATER_MIGRATIONS = (VERSIONS / '0141_referral_reward_device_fingerprint.py',)

EVENTS = 'referral_connection_events'
DEVICES = 'referral_reward_devices'

EXPECTED_INDEXES = {
    EVENTS: {
        'uq_referral_connection_events_referee_id',
        'ix_referral_connection_events_referrer_created',
        'ix_referral_connection_events_status_checked',
    },
    DEVICES: {
        'uq_referral_reward_devices_referee_hwid_source',
        'ix_referral_reward_devices_referrer_hwid',
        'ix_referral_reward_devices_hwid_created',
    },
}


def _load_migration(path: Path = MIGRATION, name: str = 'migration_0140'):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_upgrade(engine, *, up_to_head: bool = False) -> None:
    """``up_to_head`` докатывает цепь до головы: так проверяется паритет схемы."""
    paths = (MIGRATION, *LATER_MIGRATIONS) if up_to_head else (MIGRATION,)
    for path in paths:
        module = _load_migration(path, f'{path.stem}_loaded')
        with engine.begin() as conn:
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                module.upgrade()


def _create_referenced_tables(conn) -> None:
    """Минимальная users: на неё смотрят оба FK новых таблиц."""
    conn.execute(sa.text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))


def _run_downgrade(engine) -> None:
    module = _load_migration()
    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            module.downgrade()


def _index_names(inspector, table: str) -> set[str]:
    return {index['name'] or '' for index in inspector.get_indexes(table)}


def _column_names(inspector, table: str) -> set[str]:
    return {column['name'] for column in inspector.get_columns(table)}


def test_migration_0140_is_chained_after_0139() -> None:
    migration = _load_migration()
    assert migration.revision == '0140'
    assert migration.down_revision == '0139'


def test_upgrade_creates_tables_and_indexes_then_downgrade_drops_them() -> None:
    engine = sa.create_engine('sqlite:///:memory:')
    try:
        with engine.begin() as conn:
            _create_referenced_tables(conn)

        _run_upgrade(engine)

        inspector = sa.inspect(engine)
        assert {EVENTS, DEVICES} <= set(inspector.get_table_names())

        for table, expected in EXPECTED_INDEXES.items():
            actual = _index_names(inspector, table)
            assert actual == expected, f'{table}: {actual}'
            # PK уже проиндексирован движком, отдельный индекс по id не нужен.
            assert f'ix_{table}_id' not in actual

        _run_downgrade(engine)

        tables = set(sa.inspect(engine).get_table_names())
        assert EVENTS not in tables
        assert DEVICES not in tables
    finally:
        engine.dispose()


def test_upgrade_adds_missing_indexes_to_a_partially_created_table() -> None:
    """Таблица уже есть, индексов нет — миграция обязана их досоздать."""
    engine = sa.create_engine('sqlite:///:memory:')
    try:
        with engine.begin() as conn:
            _create_referenced_tables(conn)
            # Схема без индексов: так выглядит оборванная попытка или ручное
            # создание таблицы. UNIQUE на referee_id без индекса не работает.
            conn.execute(
                sa.text(
                    f'CREATE TABLE {EVENTS} ('
                    'id INTEGER PRIMARY KEY AUTOINCREMENT, '
                    'referrer_id INTEGER NOT NULL, '
                    'referee_id INTEGER NOT NULL, '
                    'status VARCHAR(64) NOT NULL, '
                    'matched_hwid VARCHAR(255), '
                    "days_granted INTEGER NOT NULL DEFAULT '0', "
                    'first_connected_at DATETIME, '
                    'checked_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, '
                    'created_at DATETIME DEFAULT CURRENT_TIMESTAMP)'
                )
            )

        _run_upgrade(engine)

        inspector = sa.inspect(engine)
        assert {EVENTS, DEVICES} <= set(inspector.get_table_names())
        for table, expected in EXPECTED_INDEXES.items():
            actual = _index_names(inspector, table)
            assert actual == expected, f'{table}: {actual}'

        _run_downgrade(engine)

        tables = set(sa.inspect(engine).get_table_names())
        assert EVENTS not in tables
        assert DEVICES not in tables
    finally:
        engine.dispose()


def test_upgraded_schema_matches_fresh_install(tmp_path) -> None:
    fresh = sa.create_engine(f'sqlite:///{tmp_path / "fresh.db"}')
    upgraded = sa.create_engine(f'sqlite:///{tmp_path / "upgraded.db"}')
    try:
        with fresh.begin() as conn:
            _create_referenced_tables(conn)
        Base.metadata.create_all(
            fresh,
            tables=[ReferralConnectionEvent.__table__, ReferralRewardDevice.__table__],
            checkfirst=True,
        )

        with upgraded.begin() as conn:
            _create_referenced_tables(conn)
        # Паритет проверяется на голове цепи: последующие ревизии расширяют ту же
        # таблицу, и модель описывает именно голову, а не 0140 в отдельности.
        _run_upgrade(upgraded, up_to_head=True)

        fresh_inspector = sa.inspect(fresh)
        upgraded_inspector = sa.inspect(upgraded)

        for table in (EVENTS, DEVICES):
            assert _column_names(fresh_inspector, table) == _column_names(upgraded_inspector, table)
            fresh_indexes = _index_names(fresh_inspector, table)
            assert fresh_indexes == _index_names(upgraded_inspector, table)
            # Индексы самой 0140 обязаны быть на месте — остальные добавляют
            # последующие ревизии.
            assert EXPECTED_INDEXES[table] <= fresh_indexes
    finally:
        fresh.dispose()
        upgraded.dispose()
