"""отпечаток устройства в награждённых реферальных устройствах

HWID генерирует клиент, поэтому Happ и v2RayTun на одном телефоне дают разные
HWID — точная проверка пересечений такой обход не видит. Пять nullable-колонок
хранят отпечаток устройства на момент награды, чтобы при совпадении с уже
награждённым рефералом того же пригласившего отправить уведомление в админ-чат.

Колонки не участвуют в решении о награде: блокировки по IP/отпечатку нет.
``NULL`` — нормальное состояние для строк бонуса за первую покупку, который их
не заполняет.

Индексы досоздаются идемпотентно: таблица может существовать из ``create_all``
на свежей установке.

Revision ID: 0141
Revises: 0140
Create Date: 2026-12-05
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = '0141'
down_revision: Union[str, None] = '0140'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'referral_reward_devices'

# (имя, колонка, тип) — порядок совпадает с объявлением в модели.
COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ('request_ip', sa.String(64)),
    ('platform', sa.String(64)),
    ('device_model', sa.String(255)),
    ('os_version', sa.String(128)),
    ('user_agent', sa.Text()),
)

INDEXES: tuple[tuple[str, list[str]], ...] = (
    (
        f'ix_{TABLE}_referrer_fingerprint',
        ['referrer_id', 'platform', 'device_model', 'os_version'],
    ),
    (f'ix_{TABLE}_referrer_ip', ['referrer_id', 'request_ip']),
)


def _inspector() -> sa.Inspector:
    return sa.inspect(op.get_bind())


def _has_table() -> bool:
    return TABLE in _inspector().get_table_names()


def _column_names() -> set[str]:
    return {column['name'] for column in _inspector().get_columns(TABLE)}


def _index_names() -> set[str]:
    return {index['name'] for index in _inspector().get_indexes(TABLE)}


def upgrade() -> None:
    if not _has_table():
        return

    existing_columns = _column_names()
    missing = [(name, type_) for name, type_ in COLUMNS if name not in existing_columns]
    if missing:
        with op.batch_alter_table(TABLE) as batch:
            for name, type_ in missing:
                batch.add_column(sa.Column(name, type_, nullable=True))

    existing_indexes = _index_names()
    for name, columns in INDEXES:
        if name in existing_indexes:
            continue
        op.create_index(name, TABLE, columns)


def downgrade() -> None:
    if not _has_table():
        return

    existing_indexes = _index_names()
    for name, _columns in INDEXES:
        if name in existing_indexes:
            op.drop_index(name, table_name=TABLE)

    existing_columns = _column_names()
    present = [(name, type_) for name, type_ in COLUMNS if name in existing_columns]
    if present:
        with op.batch_alter_table(TABLE) as batch:
            for name, _type in present:
                batch.drop_column(name)
