"""Weekly brief: publish one now (people only). It lands at the top of the approval queue."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_human_user
from app.models.user import User
from app.services import weekly_brief

router = APIRouter(prefix="/weekly-brief", tags=["weekly-brief"])


@router.post("/run")
async def run_weekly_brief(user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    return await weekly_brief.publish(db, user.household_id)
