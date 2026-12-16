"""Бонус пригласившему за первое подключение реферала к VPN.

Событие решается один раз и навсегда: терминальные статусы пишутся в
``referral_connection_events``, а UNIQUE по ``referee_id`` делает повторную
награду структурно невозможной. Временные сбои панели или БД терминальной
строки не создают — тогда событие просто перепроверится вебхуком или фоновым
опросом.

Схема «только дни» и положительный ``REFERRAL_CONNECTION_BONUS_DAYS`` — жёсткие
условия входа: в legacy/levels сервис не делает ни одного запроса к БД.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape as html_escape
from typing import Any

import structlog
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.crud.referral import get_user_campaign_id
from app.database.crud.subscription import add_reward_days
from app.database.database import AsyncSessionLocal
from app.database.models import (
    ReferralConnectionEvent,
    ReferralEarning,
    ReferralRewardDevice,
    ReferralRewardType,
    User,
)
from app.services.referral_purchase_service import (
    _lock_referrer_target,
    get_pair_referrer_target_days,
    get_referrer_pair_days,
    lock_referral_pair,
    pair_reward_guard,
)
from app.services.referral_reward_service import (
    REASON_CONNECTION_BONUS,
    REASON_REGISTRATION_DAYS_ONLY,
)
from app.utils.panel_identity import collect_panel_user_ids


logger = structlog.get_logger(__name__)


def extract_device_hwid(device: Any) -> str | None:
    """HWID из элемента ответа панели ``get_user_devices_all``.

    Панель разных версий называет поле по-разному, поэтому смотрим три ключа.
    """
    hwid = device.get('hwid') or device.get('deviceId') or device.get('id')
    return str(hwid) if hwid else None


async def collect_panel_hwids(api: Any, panel_user_ids: list[int]) -> set[str]:
    """Все HWID, привязанные к панельным аккаунтам пользователя."""
    hwids: set[str] = set()
    for panel_user_id in panel_user_ids:
        response = await api.get_user_devices_all(panel_user_id)
        for device in (response or {}).get('devices', []) or []:
            hwid = extract_device_hwid(device)
            if hwid:
                hwids.add(hwid)
    return hwids


@dataclass(frozen=True, slots=True)
class PanelDeviceSnapshot:
    """Одно устройство из ответа панели вместе с отпечатком.

    ``request_ip`` приходит не из списка устройств, а из истории запросов
    подписки — и только когда её явно попросили (``with_history=True``).
    """

    hwid: str | None
    platform: str | None
    device_model: str | None
    os_version: str | None
    user_agent: str | None
    request_ip: str | None


@dataclass(frozen=True, slots=True)
class PanelSnapshot:
    """Снимок панельных аккаунтов пользователя."""

    first_connected_at: datetime | None
    devices: tuple[PanelDeviceSnapshot, ...]


# Ограничения длины: колонки ``referral_reward_devices`` (user_agent — ``Text``,
# поэтому там ограничение не схемное, а защита от гигантской строки в ответе
# панели).
_FINGERPRINT_LIMITS: dict[str, int] = {
    'platform': 64,
    'device_model': 255,
    'os_version': 128,
    'user_agent': 4096,
    'request_ip': 64,
}


def _clean_fingerprint(value: Any, field: str) -> str | None:
    """Строка без внешних пробелов, обрезанная по размеру колонки.

    Пустая строка и не-строка превращаются в ``None``: «пусто» и «неизвестно»
    для проверки пересечений — одно и то же, и ``None == None`` совпадением
    не считается.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    cleaned = value.strip()
    if not cleaned:
        return None
    limit = _FINGERPRINT_LIMITS.get(field)
    if limit is not None and len(cleaned) > limit:
        cleaned = cleaned[:limit]
    return cleaned


def _first_fingerprint(field: str, *candidates: Any) -> str | None:
    """Первое непустое значение среди вариантов имени одного и того же поля.

    Панель называет поля по-разному в разных версиях. Откат идёт по уже
    очищенным значениям: заглушка из одних пробелов не должна перекрывать
    осмысленный второй ключ.
    """
    for candidate in candidates:
        cleaned = _clean_fingerprint(candidate, field)
        if cleaned is not None:
            return cleaned
    return None


def _parse_request_at(value: Any) -> datetime | None:
    """``requestAt`` панели как дата; ``None``, если формат не распознан.

    Сравнивать даты строками нельзя: ``Z`` и ``+00:00`` обозначают один момент,
    а сортируются по-разному, и «последняя» запись оказывалась бы случайной.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = f'{text[:-1]}+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _newest_history_record(histories: list[Any]) -> dict[str, Any] | None:
    """Самая свежая запись среди историй всех панельных аккаунтов.

    Свежесть определяется по ``requestAt``; записи с нераспознанной датой
    считаются самыми старыми, но всё равно участвуют — иначе на неизвестном
    формате IP терялся бы совсем. При равных датах выигрывает более поздний
    по порядку обхода: панель отдаёт записи от старых к новым.
    """
    best: dict[str, Any] | None = None
    best_at: datetime | None = None
    for history in histories:
        if not isinstance(history, dict):
            continue
        records = history.get('records')
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            record_at = _parse_request_at(record.get('requestAt'))
            if best is None or (record_at is not None and (best_at is None or record_at >= best_at)):
                best = record
                best_at = record_at
    return best


def _latest_request_ip(histories: list[Any]) -> str | None:
    """IP самой свежей записи среди историй запросов подписки.

    У пользователя бывает несколько панельных аккаунтов, и «последний запрос»
    должен быть один на человека, а не по одному на аккаунт: иначе в снимке
    окажутся и старый, и новый адрес, и проверка пересечений даст ложный сигнал.
    """
    latest = _newest_history_record(histories)
    if latest is None:
        return None
    return _first_fingerprint('request_ip', latest.get('requestIp'), latest.get('request_ip'))


async def _collect_panel_devices(
    api: Any,
    panel_user_ids: list[int],
    *,
    with_history: bool,
) -> list[PanelDeviceSnapshot]:
    """Устройства панельных аккаунтов с отпечатком — один проход по панели.

    Устройство без HWID не создаётся: панель не отдаёт его в списке устройств,
    и строка без HWID нарушила бы ``NOT NULL`` в ``referral_reward_devices``.

    IP берётся **один на снимок** — самый свежий запрос среди всех панельных
    аккаунтов. Панель не связывает адрес с конкретным устройством, поэтому
    привязывать старый IP к одному аккаунту, а новый к другому значило бы
    сравнивать разные моменты времени.
    """
    histories: list[Any] = []
    if with_history:
        for panel_user_id in panel_user_ids:
            try:
                histories.append(await api.get_subscription_request_history(panel_user_id))
            except Exception as error:
                # История — необязательное обогащение: без неё награда всё равно
                # решается, поэтому сбой ручки наружу не пробрасывается.
                # Ни идентификатор аккаунта, ни текст исключения не логируем:
                # первое — персональные данные, второе может содержать тело
                # ответа панели.
                logger.debug(
                    'Referral connection: request history unavailable',
                    error_type=type(error).__name__,
                )

    # Ответ панели не документирован: не-словарь или отсутствие ``devices``
    # означает «устройств нет», а не сбой всей проверки.
    request_ip = _latest_request_ip(histories)
    devices: list[PanelDeviceSnapshot] = []
    for panel_user_id in panel_user_ids:
        response = await api.get_user_devices_all(panel_user_id)
        for device in (response.get('devices') if isinstance(response, dict) else None) or []:
            if not isinstance(device, dict):
                continue
            hwid = extract_device_hwid(device)
            if not hwid:
                continue
            devices.append(
                PanelDeviceSnapshot(
                    hwid=hwid,
                    platform=_clean_fingerprint(device.get('platform'), 'platform'),
                    device_model=_first_fingerprint(
                        'device_model',
                        device.get('deviceModel'),
                        device.get('model'),
                    ),
                    os_version=_clean_fingerprint(device.get('osVersion'), 'os_version'),
                    user_agent=_first_fingerprint(
                        'user_agent',
                        device.get('userAgent'),
                        device.get('user_agent'),
                    ),
                    request_ip=request_ip,
                )
            )
    return devices


# Ограничение на текст уведомления: больше десяти строк админам не нужно.
_FINGERPRINT_MATCH_LIMIT = 10
# Запас на чтение: одна строка базы может дать и IP, и отпечаток, а сигналы
# дедуплицируются по паре (реферал, сигнал).
_FINGERPRINT_MATCH_SCAN_LIMIT = 50


@dataclass(frozen=True, slots=True)
class ConnectionResult:
    """Итог обработки первого подключения."""

    status: str
    referrer_id: int | None = None
    referee_id: int | None = None
    days_granted: int = 0
    matched_hwid: str | None = None
    next_slot_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ConnectionBonusStatus:
    """Состояние лимита бонуса для экрана партнёрки."""

    earned_days: int
    cap_days: int
    window_days: int
    next_slot_at: datetime | None
    can_earn: bool


class ReferralConnectionService:
    """Обрабатывает первое подключение и ведёт фоновый опрос пропущенных."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession] = AsyncSessionLocal,
        panel_client_factory: Callable[[], Any] | None = None,
        notifier: Callable[..., Awaitable[None]] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._panel_client_factory = panel_client_factory
        self._notifier = notifier
        self._bot: Any | None = None
        self._running = False
        self._wake_event = asyncio.Event()
        # Keyset cursor по ``ReferralEarning.id``: старые «ещё не подключились»
        # не должны вечно занимать первые строки LIMIT'а и скрывать свежие
        # подключения. Живёт между проходами; 0 — начать с самого старого.
        self._pending_cursor: int = 0

    # ------------------------------------------------------------ lifecycle

    def set_bot(self, bot: Any) -> None:
        self._bot = bot

    def is_enabled(self) -> bool:
        return settings.is_referral_connection_bonus_enabled()

    def get_check_interval_seconds(self) -> int:
        raw = getattr(settings, 'REFERRAL_CONNECTION_CHECK_INTERVAL_MINUTES', 30)
        try:
            minutes = int(raw)
        except (TypeError, ValueError):
            minutes = 30
        # Чаще минуты смысла нет: панель обновляет firstConnectedAt с задержкой.
        return max(60, minutes * 60)

    async def start_monitoring(self) -> None:
        self._running = True
        interval = self.get_check_interval_seconds()
        logger.info('🔄 Запуск проверки бонуса за подключение рефералов', interval_seconds=interval)

        while self._running:
            # Сбрасываем до прохода: событие, пришедшее во время проверки,
            # разбудит wait_for ниже и даст ещё один проход без ожидания.
            self._wake_event.clear()
            try:
                await self.run_pending_check(bot=self._bot)
            except Exception:
                logger.exception('Referral connection pending check failed')
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=interval)
            except TimeoutError:
                pass

    async def stop(self) -> None:
        self._running = False
        # Не ждём окончания интервала при остановке приложения.
        self._wake_event.set()

    # --------------------------------------------------------------- panel

    def _panel_client(self) -> Any:
        if self._panel_client_factory is not None:
            return self._panel_client_factory()
        from app.services.remnawave_service import RemnaWaveService

        return RemnaWaveService().get_api_client()

    async def _fetch_panel_snapshot(
        self,
        panel_user_ids: list[int],
        *,
        with_history: bool = False,
    ) -> PanelSnapshot:
        """Вернуть самое раннее ``firstConnectedAt`` и устройства с отпечатком.

        ``with_history`` включает запрос истории запросов подписки (нужен только
        для реферала: IP пригласившего в проверке пересечений не участвует).
        Ошибка любого запроса пробрасывается наверх, кроме истории: это
        временный сбой панели, и событие должно остаться неразрешённым для
        повтора.
        """
        if not panel_user_ids:
            return PanelSnapshot(first_connected_at=None, devices=())

        first_connected_at: datetime | None = None
        async with self._panel_client() as api:
            devices = await _collect_panel_devices(api, panel_user_ids, with_history=with_history)
            for panel_user_id in panel_user_ids:
                panel_user = await api.get_user_by_id(panel_user_id)
                if panel_user is not None:
                    connected_at = getattr(panel_user, 'first_connected_at', None)
                    if connected_at is not None and (first_connected_at is None or connected_at < first_connected_at):
                        first_connected_at = connected_at
        return PanelSnapshot(first_connected_at=first_connected_at, devices=tuple(devices))

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _result_from_event(event: ReferralConnectionEvent) -> ConnectionResult:
        return ConnectionResult(
            status=event.status,
            referrer_id=event.referrer_id,
            referee_id=event.referee_id,
            days_granted=int(event.days_granted or 0),
            matched_hwid=event.matched_hwid,
        )

    async def _get_event(self, db: AsyncSession, referee_id: int) -> ReferralConnectionEvent | None:
        result = await db.execute(
            select(ReferralConnectionEvent)
            .where(ReferralConnectionEvent.referee_id == referee_id)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def _read_existing_result(self, db: AsyncSession, referee_id: int) -> ConnectionResult | None:
        event = await self._get_event(db, referee_id)
        return self._result_from_event(event) if event is not None else None

    async def _record_terminal(
        self,
        db: AsyncSession,
        *,
        referrer_id: int,
        referee_id: int,
        status: str,
        first_connected_at: datetime | None = None,
        matched_hwid: str | None = None,
        days_granted: int = 0,
    ) -> ConnectionResult:
        """Записать терминальный исход. Гонку по ``referee_id`` проигрывает мирно."""
        now = datetime.now(UTC)
        try:
            db.add(
                ReferralConnectionEvent(
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    status=status,
                    matched_hwid=matched_hwid,
                    days_granted=days_granted,
                    first_connected_at=first_connected_at,
                    checked_at=now,
                )
            )
            await db.commit()
        except IntegrityError:
            # Параллельный вебхук/опрос уже записал исход. Возвращаем его:
            # повторная попытка не должна ни менять статус, ни начислять дни.
            await db.rollback()
            existing = await self._read_existing_result(db, referee_id)
            if existing is not None:
                return existing
            return ConnectionResult(
                status='error',
                referrer_id=referrer_id,
                referee_id=referee_id,
            )
        return ConnectionResult(
            status=status,
            referrer_id=referrer_id,
            referee_id=referee_id,
            days_granted=days_granted,
            matched_hwid=matched_hwid,
        )

    async def _load_user_with_subscriptions(self, db: AsyncSession, user_id: int) -> User | None:
        result = await db.execute(
            select(User)
            .where(User.id == user_id)
            .options(selectinload(User.subscriptions))
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    # ---------------------------------------------------------- fingerprint

    async def _find_fingerprint_matches(
        self,
        *,
        referrer_id: int,
        referee_id: int,
        devices: list[PanelDeviceSnapshot],
    ) -> list[tuple[int, str]]:
        """Пересечения отпечатка с уже награждёнными рефералами пригласившего.

        Возвращает ``(matched_referee_id, signal)``, где ``signal`` — ``'ip'``
        или ``'fingerprint'``. Это только сигнал админам: на решение о награде
        список не влияет, блокировки по IP и отпечатку нет. HWID генерирует
        клиент, поэтому Happ и v2RayTun на одном телефоне дают разные HWID и
        точная проверка пересечение не видит.

        Читает в **собственной** сессии. На PostgreSQL упавший запрос переводит
        транзакцию в состояние ``aborted``, и дальше в ней падает всё подряд —
        включая начисление дней. Отдельная сессия гарантирует, что сбой аудита
        не отравит транзакцию награды, даже если вызывающий код не откатился.

        Пустые значения не сравниваются никогда: ``NULL`` — это «неизвестно»,
        а не «совпало», поэтому ``None == None`` совпадением не становится.
        """
        ips = {device.request_ip for device in devices if device.request_ip}
        fingerprints = {
            (device.platform, device.device_model, device.os_version)
            for device in devices
            if device.platform and device.device_model and device.os_version
        }
        if not ips and not fingerprints:
            return []

        # Грубый фильтр в SQL: сравнение с NULL не истинно, поэтому строки без
        # отпечатка сюда не попадут. Точная проверка — ниже, по значению.
        conditions = []
        if ips:
            conditions.append(ReferralRewardDevice.request_ip.in_(ips))
        for platform, device_model, os_version in sorted(fingerprints):
            conditions.append(
                and_(
                    ReferralRewardDevice.platform == platform,
                    ReferralRewardDevice.device_model == device_model,
                    ReferralRewardDevice.os_version == os_version,
                )
            )

        async with self._session_factory() as audit_db:
            rows = (
                await audit_db.execute(
                    select(
                        ReferralRewardDevice.referee_id,
                        ReferralRewardDevice.request_ip,
                        ReferralRewardDevice.platform,
                        ReferralRewardDevice.device_model,
                        ReferralRewardDevice.os_version,
                    )
                    .where(
                        ReferralRewardDevice.referrer_id == referrer_id,
                        ReferralRewardDevice.referee_id != referee_id,
                        ReferralRewardDevice.rewarded.is_(True),
                        or_(*conditions),
                    )
                    .order_by(ReferralRewardDevice.id.asc())
                    .limit(_FINGERPRINT_MATCH_SCAN_LIMIT)
                )
            ).all()

        matches: list[tuple[int, str]] = []
        seen: set[tuple[int, str]] = set()

        def _remember(matched_referee_id: Any, signal: str) -> None:
            key = (int(matched_referee_id), signal)
            if key in seen or len(matches) >= _FINGERPRINT_MATCH_LIMIT:
                return
            seen.add(key)
            matches.append(key)

        for row in rows:
            matched_referee_id, row_ip, row_platform, row_model, row_os = row
            if row_ip and row_ip.strip() in ips:
                _remember(matched_referee_id, 'ip')
            if row_platform and row_model and row_os:
                if (row_platform.strip(), row_model.strip(), row_os.strip()) in fingerprints:
                    _remember(matched_referee_id, 'fingerprint')
        return matches

    async def _notify_fingerprint_matches(
        self,
        *,
        referrer_id: int,
        referee_id: int,
        matches: list[tuple[int, str]],
        bot: Any = None,
    ) -> None:
        """Best-effort сигнал в админ-чат о совпадении устройства у рефералов.

        Сбой админ-чата не имеет права ничего сломать: награда уже закоммичена.
        Повторного сообщения по паре не будет: событие терминально, а повторный
        вызов возвращает сохранённый исход и до награды не доходит.
        """
        if not matches:
            return

        bot = bot if bot is not None else self._bot
        if bot is None:
            return

        try:
            from app.services.admin_notification_service import (
                AdminNotificationService,
                NotificationCategory,
            )

            service = AdminNotificationService(bot)
            # Выключенный или ненастроенный админ-чат — тихо пропускаем.
            if not service.is_enabled:
                return
            if not service.category_enabled.get(NotificationCategory.PARTNERS, True):
                return

            # user_agent в текст не попадает: админам достаточно факта
            # пересечения и пары идентификаторов.
            signal_labels = {'ip': 'IP', 'fingerprint': 'отпечаток'}
            signal_text = ', '.join(dict.fromkeys(signal_labels.get(signal, signal) for _rid, signal in matches))
            lines = [
                '⚠️ <b>Совпадение устройства у рефералов</b>',
                '',
                f'Пригласивший: <code>{html_escape(str(referrer_id))}</code>',
                f'Новый реферал: <code>{html_escape(str(referee_id))}</code>',
                f'Сигнал: {html_escape(signal_text)}',
                '',
                'Совпало с уже награждёнными:',
            ]
            for matched_referee_id, signal in matches:
                label = signal_labels.get(signal, signal)
                lines.append(f'• реферал <code>{html_escape(str(matched_referee_id))}</code> — {html_escape(label)}')

            await service.send_admin_notification('\n'.join(lines), category=NotificationCategory.PARTNERS)
        except Exception as error:
            logger.warning(
                'Failed to send referral fingerprint admin notification',
                referee_id=referee_id,
                referrer_id=referrer_id,
                error_type=type(error).__name__,
            )

    # ------------------------------------------------------------- process

    async def process_first_connection(self, referee_id: int, *, source: str, bot: Any = None) -> ConnectionResult:
        """Решить бонус за первое подключение приглашённого.

        ``pending`` и ``not_referred`` не создают строку события. ``error`` —
        временный сбой: следующий вызов (вебхук или опрос) повторит проверку.
        """
        async with pair_reward_guard(referee_id):
            return await self._process_first_connection_locked(referee_id, source=source, bot=bot)

    async def _process_first_connection_locked(
        self,
        referee_id: int,
        *,
        source: str,
        bot: Any = None,
    ) -> ConnectionResult:
        if not self.is_enabled():
            return ConnectionResult(status='not_referred', referee_id=referee_id)

        async with self._session_factory() as db:
            referee = await self._load_user_with_subscriptions(db, referee_id)
            if referee is None or not referee.referred_by_id or referee.referred_by_id == referee.id:
                return ConnectionResult(status='not_referred', referee_id=referee_id)

            referrer_id = int(referee.referred_by_id)

            # Якорь регистрации — единственное доказательство, что пара пришла
            # из реферальной ссылки, а не из админской привязки. Кампанийные
            # регистрации бонус не получают, но ``anchor.campaign_id`` для этого
            # не годится: якорь пишется в момент регистрации, а запись кампании
            # появляется ПОЗЖЕ (бот и кабинет вызывают бонус кампании после
            # реферальной регистрации, а партнёрская кампания — ещё и через
            # отдельный сервис). Поэтому спрашиваем факт кампании на момент
            # решения, а не снимок в якоре.
            anchor_result = await db.execute(
                select(ReferralEarning)
                .where(
                    ReferralEarning.user_id == referrer_id,
                    ReferralEarning.referral_id == referee_id,
                    ReferralEarning.reason == REASON_REGISTRATION_DAYS_ONLY,
                )
                .limit(1)
            )
            anchor = anchor_result.scalar_one_or_none()
            if anchor is None or anchor.campaign_id is not None:
                return ConnectionResult(
                    status='not_referred',
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                )

            campaign_id = await get_user_campaign_id(db, referee_id)
            if campaign_id is not None:
                return ConnectionResult(
                    status='not_referred',
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                )

            existing = await self._read_existing_result(db, referee_id)
            if existing is not None:
                return existing

            try:
                referee_snapshot = await self._fetch_panel_snapshot(
                    collect_panel_user_ids(referee),
                    with_history=True,
                )
            except Exception as error:
                logger.warning(
                    'Referral connection check postponed: panel unavailable',
                    referee_id=referee_id,
                    referrer_id=referrer_id,
                    error=str(error),
                )
                return ConnectionResult(
                    status='error',
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                )

            first_connected_at = referee_snapshot.first_connected_at
            referee_hwids = {device.hwid for device in referee_snapshot.devices if device.hwid}

            now = datetime.now(UTC)
            anchor_created_at = anchor.created_at or now
            expiry_at = anchor_created_at + timedelta(days=settings.REFERRAL_CONNECTION_EXPIRY_DAYS)

            if first_connected_at is None:
                if now > expiry_at:
                    return await self._record_terminal(
                        db,
                        referrer_id=referrer_id,
                        referee_id=referee_id,
                        status='expired',
                    )
                return ConnectionResult(
                    status='pending',
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                )

            # Допуск на расхождение часов: firstConnectedAt приходит от панели,
            # anchor.created_at — от БД. Без допуска пара секунд разницы навсегда
            # закрывала бы легитимную пару как «подключился до регистрации», но
            # и слишком широкий допуск позволил бы наградить уже существующий
            # аккаунт. Поэтому допуск вынесен в настройку.
            skew = timedelta(seconds=max(0, int(settings.REFERRAL_CONNECTION_CLOCK_SKEW_SECONDS)))
            if first_connected_at < anchor_created_at - skew:
                return await self._record_terminal(
                    db,
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    status='not_new',
                    first_connected_at=first_connected_at,
                )

            # Подключение должно состояться внутри окна, а не только факт его
            # наличия: иначе опрос через полгода наградил бы «первое» подключение
            # по ссылке, привязка которой уже потеряла смысл.
            if first_connected_at > expiry_at:
                return await self._record_terminal(
                    db,
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    status='expired',
                    first_connected_at=first_connected_at,
                )

            if not referee_hwids and settings.REFERRAL_CONNECTION_REQUIRE_HWID:
                return await self._record_terminal(
                    db,
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    status='no_hwid',
                    first_connected_at=first_connected_at,
                )

            try:
                referrer = await self._load_user_with_subscriptions(db, referrer_id)
                if referrer is None:
                    return await self._record_terminal(
                        db,
                        referrer_id=referrer_id,
                        referee_id=referee_id,
                        status='no_target',
                        first_connected_at=first_connected_at,
                    )
                # История запросов пригласившего не нужна: сравниваем только
                # отпечаток нового реферала, поэтому не тратим запросы панели.
                referrer_snapshot = await self._fetch_panel_snapshot(
                    collect_panel_user_ids(referrer),
                    with_history=False,
                )
                referrer_hwids = {device.hwid for device in referrer_snapshot.devices if device.hwid}
            except Exception as error:
                logger.warning(
                    'Referral connection check postponed: referrer panel unavailable',
                    referee_id=referee_id,
                    referrer_id=referrer_id,
                    error=str(error),
                )
                return ConnectionResult(
                    status='error',
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                )

            shared = referee_hwids & referrer_hwids
            if shared:
                return await self._record_terminal(
                    db,
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    status='hwid_match',
                    first_connected_at=first_connected_at,
                    matched_hwid=min(shared),
                )

            # Кластер уже награждённых рефералов: тот же девайс не должен
            # приносить дни второй раз под другим аккаунтом.
            if referee_hwids:
                cluster_result = await db.execute(
                    select(ReferralRewardDevice.hwid).where(
                        ReferralRewardDevice.referrer_id == referrer_id,
                        ReferralRewardDevice.referee_id != referee_id,
                        ReferralRewardDevice.rewarded.is_(True),
                        ReferralRewardDevice.hwid.in_(referee_hwids),
                    )
                )
                cluster_hwids = set(cluster_result.scalars().all())
                if cluster_hwids:
                    return await self._record_terminal(
                        db,
                        referrer_id=referrer_id,
                        referee_id=referee_id,
                        status='hwid_match',
                        first_connected_at=first_connected_at,
                        matched_hwid=min(cluster_hwids),
                    )

            # Пересечение отпечатка с уже награждённым рефералом того же
            # пригласившего — сигнал админам, а не блокировка: HWID генерирует
            # клиент, поэтому тот же телефон под другим клиентом даёт другой
            # HWID. Результат считается до коммита, но на решение не влияет,
            # поэтому и сбой самой проверки не имеет права задержать награду:
            # без сигнала админам пара всё равно награждается.
            try:
                fingerprint_matches = await self._find_fingerprint_matches(
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    devices=list(referee_snapshot.devices),
                )
            except Exception as error:
                logger.warning(
                    'Referral connection fingerprint check skipped',
                    referee_id=referee_id,
                    referrer_id=referrer_id,
                    error_type=type(error).__name__,
                )
                fingerprint_matches = []

            # Лок пары сериализует окно и начисление: два реферала,
            # подключившиеся одновременно, не должны оба увидеть 12 дней.
            # Порядок тот же, что в учёте первой покупки: оба сервиса читают
            # общий бонус за пару под одним локом.
            if not await lock_referral_pair(db, referee_id=referee_id, referrer_id=referrer_id):
                return await self._record_terminal(
                    db,
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    status='no_target',
                    first_connected_at=first_connected_at,
                )

            window_days = settings.REFERRAL_CONNECTION_WINDOW_DAYS
            cap_days = settings.REFERRAL_CONNECTION_CAP_DAYS
            bonus_days = settings.REFERRAL_CONNECTION_BONUS_DAYS
            window_start = now - timedelta(days=window_days)
            granted_result = await db.execute(
                select(func.coalesce(func.sum(ReferralEarning.days_granted), 0)).where(
                    ReferralEarning.user_id == referrer_id,
                    ReferralEarning.reason == REASON_CONNECTION_BONUS,
                    ReferralEarning.created_at > window_start,
                )
            )
            granted_days = int(granted_result.scalar_one() or 0)
            # Награда выдаётся полными днями, а не «сколько осталось до потолка»:
            # недоделанный бонус выглядел бы в подписке случайным числом, а
            # обещание на экране — обманом. Поэтому решение бинарное: пока
            # лимит не исчерпан, платим полные дни; если сумма уже достигла
            # потолка — закрываем пару. При дефолтных 3/15 сумма упирается ровно
            # в 15; при некратной настройке (например 4/15) последняя награда
            # может перешагнуть потолок на остаток — это принятое поведение.
            if granted_days >= cap_days:
                return await self._record_terminal(
                    db,
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    status='cap_reached',
                    first_connected_at=first_connected_at,
                )

            # Подключение и первая покупка — один общий бонус за друга. Аванс
            # платится только из остатка до настроенной награды, поэтому покупка
            # после него доплатит разницу, а не полную сумму. Если покупка уже
            # оплатила потолок, подключение не оплачивается вовсе; если награда
            # за покупку выключена, подключение остаётся самостоятельным.
            pair_target_days = get_pair_referrer_target_days()
            if pair_target_days > 0:
                pair_granted_days = await get_referrer_pair_days(
                    db,
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                )
                pair_remaining_days = max(0, pair_target_days - pair_granted_days)
                if pair_remaining_days <= 0:
                    return await self._record_terminal(
                        db,
                        referrer_id=referrer_id,
                        referee_id=referee_id,
                        status='pair_covered',
                        first_connected_at=first_connected_at,
                    )
                # Аванс не может превысить цель: иначе остаток за покупку стал
                # бы отрицательным и пара получила бы больше обещанного.
                bonus_days = min(bonus_days, pair_remaining_days)

            target = await _lock_referrer_target(db, referrer_id)
            if target is None:
                return await self._record_terminal(
                    db,
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    status='no_target',
                    first_connected_at=first_connected_at,
                )

            try:
                extended = await add_reward_days(db, target, bonus_days)
            except SQLAlchemyError as error:
                await db.rollback()
                logger.error(
                    'Referral connection bonus failed while extending subscription',
                    referee_id=referee_id,
                    referrer_id=referrer_id,
                    error=str(error),
                    exc_info=True,
                )
                return ConnectionResult(
                    status='error',
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                )

            if extended is None:
                await db.rollback()
                return await self._record_terminal(
                    db,
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    status='no_target',
                    first_connected_at=first_connected_at,
                )

            subscription_id = extended.id
            tariff_id = extended.tariff_id

            _recorded_hwids: set[str] = set()

            try:
                db.add(
                    ReferralEarning(
                        user_id=referrer_id,
                        referral_id=referee_id,
                        amount_kopeks=0,
                        reason=REASON_CONNECTION_BONUS,
                        reward_type=ReferralRewardType.DAYS.value,
                        level=1,
                        days_granted=bonus_days,
                        tariff_id=tariff_id,
                    )
                )
                db.add(
                    ReferralConnectionEvent(
                        referrer_id=referrer_id,
                        referee_id=referee_id,
                        status='rewarded',
                        days_granted=bonus_days,
                        first_connected_at=first_connected_at,
                        checked_at=now,
                    )
                )
                for device in referee_snapshot.devices:
                    if not device.hwid or device.hwid in _recorded_hwids:
                        # Панель не отдаёт устройство без HWID, но ответ бывает
                        # произвольным: строка без HWID нарушила бы NOT NULL.
                        # Дубль HWID нарушил бы UNIQUE(referee_id, hwid, source).
                        continue
                    _recorded_hwids.add(device.hwid)
                    db.add(
                        ReferralRewardDevice(
                            referrer_id=referrer_id,
                            referee_id=referee_id,
                            hwid=device.hwid,
                            source='connection',
                            rewarded=True,
                            request_ip=device.request_ip,
                            platform=device.platform,
                            device_model=device.device_model,
                            os_version=device.os_version,
                            user_agent=device.user_agent,
                        )
                    )
                await db.commit()
            except IntegrityError:
                # Уникальный referee_id: параллельная попытка уже закрыла пару
                # и, возможно, начислила дни. Её транзакция — источник правды.
                await db.rollback()
                existing = await self._read_existing_result(db, referee_id)
                if existing is not None:
                    return existing
                logger.error(
                    'Referral connection reward conflicted without a stored event',
                    referee_id=referee_id,
                    referrer_id=referrer_id,
                )
                return ConnectionResult(
                    status='error',
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                )
            except SQLAlchemyError as error:
                await db.rollback()
                logger.error(
                    'Referral connection reward failed, transaction rolled back',
                    referee_id=referee_id,
                    referrer_id=referrer_id,
                    error=str(error),
                    exc_info=True,
                )
                return ConnectionResult(
                    status='error',
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                )

        # Побочные эффекты — строго после коммита: сбой панели, Lava или
        # телеграма не имеет права откатить уже выданные дни.
        try:
            await self._post_commit_reward_effects(
                referrer_id=referrer_id,
                subscription_id=subscription_id,
                days=bonus_days,
                referee_id=referee_id,
                bot=bot,
            )
        except Exception:
            logger.exception(
                'Failed to run referral connection post-commit effects',
                referee_id=referee_id,
                referrer_id=referrer_id,
                subscription_id=subscription_id,
            )

        # Сигнал админам — тоже только после коммита и так же best-effort:
        # падение проверки или телеграма не имеет права отменить уже выданные
        # дни и вернуть ошибку вместо 'rewarded'.
        if fingerprint_matches:
            try:
                await self._notify_fingerprint_matches(
                    referrer_id=referrer_id,
                    referee_id=referee_id,
                    matches=fingerprint_matches,
                    bot=bot,
                )
            except Exception:
                logger.exception(
                    'Failed to notify admins about a shared referral device',
                    referee_id=referee_id,
                    referrer_id=referrer_id,
                )

        logger.info(
            'Referral connection bonus rewarded',
            referee_id=referee_id,
            referrer_id=referrer_id,
            days=bonus_days,
            source=source,
        )
        return ConnectionResult(
            status='rewarded',
            referrer_id=referrer_id,
            referee_id=referee_id,
            days_granted=bonus_days,
        )

    # --------------------------------------------------------- bonus status

    async def get_bonus_status(
        self,
        db: AsyncSession,
        referrer_id: int,
        *,
        now: datetime | None = None,
    ) -> ConnectionBonusStatus:
        """Сколько дней начислено за окно и когда откроется следующий слот."""
        now = now or datetime.now(UTC)
        window_days = settings.REFERRAL_CONNECTION_WINDOW_DAYS
        cap_days = settings.REFERRAL_CONNECTION_CAP_DAYS
        window_start = now - timedelta(days=window_days)

        rows = (
            (
                await db.execute(
                    select(ReferralEarning)
                    .where(
                        ReferralEarning.user_id == referrer_id,
                        ReferralEarning.reason == REASON_CONNECTION_BONUS,
                        ReferralEarning.created_at > window_start,
                    )
                    .order_by(ReferralEarning.created_at.asc(), ReferralEarning.id.asc())
                )
            )
            .scalars()
            .all()
        )
        earned_days = sum(int(row.days_granted or 0) for row in rows)
        if earned_days < cap_days:
            return ConnectionBonusStatus(
                earned_days=earned_days,
                cap_days=cap_days,
                window_days=window_days,
                next_slot_at=None,
                can_earn=True,
            )

        remaining = earned_days
        last_removed: ReferralEarning | None = None
        for row in rows:
            if remaining < cap_days:
                break
            remaining -= int(row.days_granted or 0)
            last_removed = row

        next_slot_at = last_removed.created_at + timedelta(days=window_days) if last_removed is not None else None
        return ConnectionBonusStatus(
            earned_days=earned_days,
            cap_days=cap_days,
            window_days=window_days,
            next_slot_at=next_slot_at,
            can_earn=False,
        )

    # ----------------------------------------------------------- pending scan

    async def _pending_page(
        self,
        db: AsyncSession,
        *,
        after_id: int,
        limit: int,
    ) -> list[tuple[int, int]]:
        """Одна страница кандидатов после ``after_id`` в порядке возрастания id."""
        result = await db.execute(
            select(ReferralEarning.id, ReferralEarning.referral_id)
            .join(User, User.id == ReferralEarning.referral_id)
            .where(
                ReferralEarning.reason == REASON_REGISTRATION_DAYS_ONLY,
                ReferralEarning.campaign_id.is_(None),
                ReferralEarning.id > after_id,
                ~exists(
                    select(ReferralConnectionEvent.id).where(
                        ReferralConnectionEvent.referee_id == ReferralEarning.referral_id
                    )
                ),
            )
            .order_by(ReferralEarning.id.asc())
            .limit(limit)
        )
        return [(int(anchor_id), int(referee_id)) for anchor_id, referee_id in result.all()]

    async def run_pending_check(self, *, limit: int = 100, bot: Any = None) -> int:
        """Наградить подключившихся, чей вебхук потерялся. Возвращает число закрытых.

        Страницы идут по возрастанию ``ReferralEarning.id`` от сохранённого
        курсора. «Ещё не подключился» — не терминальный статус: без курсора
        сотня таких строк навсегда занимала бы начало выборки, и реферал,
        подключившийся позже, никогда бы не проверялся. Дойдя до конца,
        курсор сбрасывается и следующий проход снова начинает с самого старого.
        """
        if not self.is_enabled():
            return 0

        async with self._session_factory() as db:
            page = await self._pending_page(db, after_id=self._pending_cursor, limit=limit)
            if not page and self._pending_cursor != 0:
                self._pending_cursor = 0
                page = await self._pending_page(db, after_id=0, limit=limit)
            if not page:
                self._pending_cursor = 0
                return 0

        processed = 0
        for anchor_id, referee_id in page:
            # Один сбойный кандидат не должен останавливать страницу: курсор
            # сдвигается только после цикла, и исключение наружу означало бы,
            # что та же страница повторяется вечно, а более новые кандидаты за
            # ней не проверяются никогда.
            try:
                result = await self.process_first_connection(referee_id, source='poll', bot=bot)
            except Exception:
                logger.exception(
                    'Referral connection candidate failed, continuing the page',
                    referee_id=referee_id,
                    anchor_id=anchor_id,
                )
                continue
            if result.status != 'pending':
                processed += 1
        self._pending_cursor = page[-1][0]

        if processed:
            logger.info('Referral connection pending check finished', processed=processed)
        return processed

    # ------------------------------------------------------ post-commit hook

    async def _post_commit_reward_effects(
        self,
        *,
        referrer_id: int,
        subscription_id: int,
        days: int,
        referee_id: int | None = None,
        bot: Any = None,
    ) -> None:
        """Синхронизировать панель, сдвинуть Lava и уведомить пригласившего."""
        from app.database.models import Subscription
        from app.services.payment.lava import shift_lava_next_charge_after_manual_extension
        from app.services.referral_purchase_service import (
            get_pair_referrer_target_days,
            get_referrer_pair_days,
            has_first_purchase_marker,
        )
        from app.services.remnawave_retry_queue import remnawave_retry_queue
        from app.services.subscription_service import SubscriptionService

        remaining_days = 0
        async with self._session_factory() as db:
            subscription = await db.get(Subscription, subscription_id)
            if subscription is None:
                return

            subscription_user_id = subscription.user_id
            try:
                synced = await SubscriptionService().sync_remnawave_user(db, subscription)
            except Exception as error:
                logger.error(
                    'Failed to sync referral connection reward subscription',
                    subscription_id=subscription_id,
                    error=str(error),
                )
                remnawave_retry_queue.enqueue(
                    subscription_id=subscription_id,
                    user_id=subscription_user_id,
                    action='update',
                )
            else:
                if synced is None:
                    logger.warning(
                        'Referral connection reward sync returned no result',
                        subscription_id=subscription_id,
                    )
                    remnawave_retry_queue.enqueue(
                        subscription_id=subscription_id,
                        user_id=subscription_user_id,
                        action='update',
                    )

            try:
                await shift_lava_next_charge_after_manual_extension(db, subscription_id, days)
            except Exception as error:
                logger.warning(
                    'Failed to shift Lava charge after referral connection reward',
                    subscription_id=subscription_id,
                    error=str(error),
                )

            # Остаток до цели за друга читается после коммита аванса: №7
            # показывает реальную доплату за покупку, а не максимум из настроек.
            # Уже записанный маркер первой покупки (короткая покупка или
            # поздняя привязка) означает, что доплаты не будет: обещать её
            # нельзя, даже если леджер пары ещё не дошёл до цели.
            if referee_id is not None and settings.is_referral_program_enabled():
                try:
                    target_days = get_pair_referrer_target_days()
                    marker_present = await has_first_purchase_marker(db, referee_id)
                    if target_days > 0 and not marker_present:
                        granted_days = await get_referrer_pair_days(
                            db,
                            referrer_id=referrer_id,
                            referee_id=referee_id,
                        )
                        remaining_days = max(0, target_days - granted_days)
                except Exception as error:  # pragma: no cover - defensive logging
                    logger.warning(
                        'Failed to read remaining referral purchase days',
                        referee_id=referee_id,
                        referrer_id=referrer_id,
                        error=str(error),
                    )
                    remaining_days = 0

            referrer = await db.get(User, referrer_id)
            if referrer is None:
                return

        await self._notify_referrer(
            referrer=referrer,
            days=days,
            bot=bot,
            remaining_days=remaining_days,
        )

    async def _notify_referrer(self, *, referrer: User, days: int, bot: Any, remaining_days: int = 0) -> None:
        if self._notifier is not None:
            await self._notifier(referrer=referrer, days=days, bot=bot)
            return

        if bot is None:
            return

        from app.services.referral_service import send_referral_notification
        from app.utils.referral_ui import (
            ICON_HOME_ID,
            ICON_SHARE_ID,
            build_connection_notice,
            notification_button,
        )

        await send_referral_notification(
            bot,
            referrer.telegram_id,
            build_connection_notice(days, remaining_days=remaining_days),
            user=referrer,
            bonus_days=days,
            level=1,
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        notification_button(
                            'Пригласить друга',
                            'menu_referrals',
                            ICON_SHARE_ID,
                            primary=True,
                        )
                    ],
                    [notification_button('Главное меню', 'back_to_menu', ICON_HOME_ID)],
                ]
            ),
        )


referral_connection_service = ReferralConnectionService()
