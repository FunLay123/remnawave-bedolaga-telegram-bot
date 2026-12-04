"""referral connection bonus tables

Бонус пригласившему за первое подключение реферала к VPN (схема «только дни»)
нуждается в двух таблицах:

  1. ``referral_connection_events`` — решение по паре «пригласивший ↔ приглашённый»,
     принятое один раз. Терминальные статусы не дают наградить дважды, а
     UNIQUE на ``referee_id`` закрывает гонку между вебхуком панели и фоновым
     опросом: оба могут увидеть отсутствие строки одновременно.

  2. ``referral_reward_devices`` — HWID, уже принёсшие награду. Пересечение
     устройств нового реферала с устройствами пригласившего или его других
     награждённых рефералов блокирует награду (накрутка пересозданием аккаунтов).

Обе таблицы создаются с ``IF NOT EXISTS``-поведением через проверку списка
таблиц: на свежей установке ``create_all`` из метаданных мог уже их создать.
Если таблица существует, но каких-то индексов нет (оборванная попытка,
ручное создание), миграция досоздаёт только недостающие: UNIQUE на
``referee_id`` — не оптимизация, а защита от двойной награды.

Revision ID: 0140
Revises: 0139
Create Date: 2026-12-04
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = '0140'
down_revision: Union[str, None] = '0139'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

EVENTS_TABLE = 'referral_connection_events'
DEVICES_TABLE = 'referral_reward_devices'

# Ожидаемые индексы: (имя, колонки, уникальность). Держим рядом с созданием,
# чтобы досоздание недостающих индексов на частично существующей таблице не
# разошлось с полным созданием.
EVENTS_INDEXES: tuple[tuple[str, list[str], bool], ...] = (
    (f'uq_{EVENTS_TABLE}_referee_id', ['referee_id'], True),
    (f'ix_{EVENTS_TABLE}_referrer_created', ['referrer_id', 'created_at'], False),
    (f'ix_{EVENTS_TABLE}_status_checked', ['status', 'checked_at'], False),
)

DEVICES_INDEXES: tuple[tuple[str, list[str], bool], ...] = (
    (f'uq_{DEVICES_TABLE}_referee_hwid_source', ['referee_id', 'hwid', 'source'], True),
    (f'ix_{DEVICES_TABLE}_referrer_hwid', ['referrer_id', 'hwid'], False),
    (f'ix_{DEVICES_TABLE}_hwid_created', ['hwid', 'created_at'], False),
)


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _ensure_indexes(
    table: str,
    expected: tuple[tuple[str, list[str], bool], ...],
) -> None:
    """Создать только отсутствующие индексы уже существующей таблицы.

    Таблица могла появиться из ``create_all`` на свежей установке — тогда
    индексы уже есть. Но если она существует частично (создана вручную или
    предыдущая попытка оборвалась), раньше миграция пропускала её целиком и
    оставляла без индексов: UNIQUE на ``referee_id`` — структурная защита от
    двойной награды, без неё миграция не выполняет своего обещания.
    """
    existing = {index['name'] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    for name, columns, unique in expected:
        if name in existing:
            continue
        op.create_index(name, table, columns, unique=unique)


def upgrade() -> None:
    existing = _existing_tables()

    if EVENTS_TABLE not in existing:
        op.create_table(
            EVENTS_TABLE,
            sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column('referrer_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('referee_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            # Терминальный статус: rewarded / hwid_match / no_hwid / cap_reached /
            # no_target / expired / not_new.
            sa.Column('status', sa.String(64), nullable=False),
            # HWID, совпавший с чужим устройством; NULL для остальных статусов.
            # 255, как у user_device_aliases.hwid: панель отдаёт id длиннее 64.
            sa.Column('matched_hwid', sa.String(255), nullable=True),
            sa.Column('days_granted', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('first_connected_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('checked_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
    # Один реферал — одно решение, навсегда.
    # Окно наград пригласившего — выборка последних N дней.
    # Фоновый опрос терминальных статусов по времени проверки.
    _ensure_indexes(EVENTS_TABLE, EVENTS_INDEXES)

    if DEVICES_TABLE not in existing:
        op.create_table(
            DEVICES_TABLE,
            sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column('referrer_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('referee_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('hwid', sa.String(255), nullable=False),
            # connection / first_purchase
            sa.Column('source', sa.String(64), nullable=False),
            sa.Column('rewarded', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
    # Одно устройство одного реферала в рамках одного источника — одна строка.
    # Пересечение с устройствами пригласившего — выборка по паре.
    # Глобальная проверка повторного появления устройства во времени.
    _ensure_indexes(DEVICES_TABLE, DEVICES_INDEXES)


def downgrade() -> None:
    existing = _existing_tables()

    # Индексы уходят вместе с таблицей и на PostgreSQL, и на SQLite.
    if DEVICES_TABLE in existing:
        op.drop_table(DEVICES_TABLE)
    if EVENTS_TABLE in existing:
        op.drop_table(EVENTS_TABLE)
