"""Property watchdog: run it now (people only). A report lands in the approval queue if there's news."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_human_user
from app.models.user import User
from app.services import property_watchdog

router = APIRouter(prefix="/property-watch", tags=["property-watch"])


@router.post("/run")
async def run_property_watch(user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    return await property_watchdog.watch(db, user.household_id)
