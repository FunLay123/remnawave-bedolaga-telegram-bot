"""Read-only traffic summary for the subscription-page backend."""

from secrets import compare_digest

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, raiseload, selectinload

from app.config import settings
from app.database.models import Subscription, Tariff
from app.utils.premium_traffic import premium_traffic_rows
from app.webapi.dependencies import get_db_session


router = APIRouter(include_in_schema=False)
logger = structlog.get_logger(__name__)


def require_subpage_token(authorization: str | None = Header(default=None)) -> None:
    token = (settings.SUBPAGE_TRAFFIC_TOKEN or '').strip()
    if len(token) < 32:
        raise HTTPException(status_code=404)
    if not compare_digest((authorization or '').encode(), f'Bearer {token}'.encode()):
        raise HTTPException(status_code=401, headers={'WWW-Authenticate': 'Bearer'})


class TrafficRequest(BaseModel):
    short_uuid: str = Field(alias='shortUuid', min_length=1, max_length=255, pattern=r'^\S+$')


@router.post('/internal/subpage/traffic', dependencies=[Depends(require_subpage_token)])
async def subscription_traffic(
    payload: TrafficRequest,
    response: Response,
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    try:
        return await _traffic_for_subscription(db, payload.short_uuid)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        # A driver can repeat the lookup key in its own error message.
        logger.error('Subscription traffic lookup failed', error_type=type(exc).__name__)
        raise HTTPException(status_code=503) from None


async def _traffic_for_subscription(db: AsyncSession, short_uuid: str) -> dict:
    # short_uuid is indexed but not unique. Never pick an arbitrary match.
    matches = await db.scalars(
        select(Subscription)
        .where(Subscription.remnawave_short_uuid == short_uuid)
        .options(
            raiseload('*'),
            load_only(Subscription.id, Subscription.tariff_id, Subscription.connected_squads),
            selectinload(Subscription.tariff).load_only(Tariff.server_traffic_limits),
        )
        .limit(2)
    )
    subscriptions = matches.all()
    if len(subscriptions) != 1:
        raise HTTPException(status_code=404)
    subscription = subscriptions[0]
    if subscription.tariff is None:
        return {'items': []}
    rows = await premium_traffic_rows(subscription, subscription.tariff, db)
    return {
        'items': [
            {'name': row.name or 'Белые списки', 'usedBytes': row.used_bytes, 'limitBytes': row.limit_bytes}
            for row in rows
        ]
    }
