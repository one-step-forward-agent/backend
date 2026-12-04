import jwt
from fastapi import APIRouter, Cookie, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ACCESS_COOKIE, oauth2_scheme
from app.core.auth import decode_access_token
from app.core.database import get_session
from app.journey_schemas import VisitSnapshot
from app.models.models import User
from app.services.journeys import JourneyActionsLimit, JourneyConflict, record_visit

router = APIRouter(prefix="/api/journeys", tags=["journeys"])


async def _actor(session: AsyncSession, bearer: str | None, cookie: str | None) -> int | None:
    token = bearer or cookie
    if not token:
        return None
    try:
        user_id = decode_access_token(token)
    except (jwt.InvalidTokenError, ValueError):
        if bearer:
            raise HTTPException(401, "Токен недействителен или истёк") from None
        return None
    return await session.scalar(select(User.id).where(User.id == user_id, User.is_active.is_(True)))


@router.post("/visits", status_code=204)
async def write_visit(
    snapshot: VisitSnapshot,
    bearer: str | None = Depends(oauth2_scheme),
    cookie: str | None = Cookie(default=None, alias=ACCESS_COOKIE),
    session: AsyncSession = Depends(get_session),
):
    user_id = await _actor(session, bearer, cookie)
    if user_id is None and (snapshot.expect_authenticated or bearer):
        raise HTTPException(401, "Сначала войдите в Deyla", headers={"Cache-Control": "no-store"})
    try:
        await record_visit(session, snapshot, user_id)
    except JourneyActionsLimit:
        raise HTTPException(422, "Слишком много разных действий за посещение", headers={"Cache-Control": "no-store"}) from None
    except JourneyConflict:
        raise HTTPException(409, "Путь уже связан с другой записью", headers={"Cache-Control": "no-store"}) from None
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
