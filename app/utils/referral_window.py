"""Окно поздней привязки пригласившего.

Вынесено из ``app.handlers.start``, чтобы сервисный слой не импортировал
хендлер: ``referral_service`` и ``referral_ui`` — не место для обратной
зависимости. Здесь же живёт единственная проверка «это ещё гонка создания
аккаунта Mini App или уже старый пользователь».
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.config import settings
from app.database.models import User


def within_retroactive_referral_window(user: User, *, now: datetime | None = None) -> bool:
    """Разрешить позднюю привязку только для гонки создания аккаунта Mini App.

    /start по реферальной ссылке может прийти уже после того, как веб-приложение
    создало строку пользователя, — только в этом случае пригласившего ещё можно
    записать. Обычное нажатие ссылки старым аккаунтом привязки не даёт: окно
    отсчитывается от ``created_at`` и ограничено первыми минутами жизни строки.
    """
    created_at = getattr(user, 'created_at', None)
    if created_at is None:
        return False
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    age = moment - created_at
    return timedelta(0) <= age <= timedelta(minutes=settings.REFERRAL_RETROACTIVE_WINDOW_MINUTES)
