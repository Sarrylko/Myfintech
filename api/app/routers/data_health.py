"""Data quality agent: the live "Data health" list, and suggesting fixes (people only)."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user, get_human_user
from app.models.user import User
from app.services import data_health

router = APIRouter(prefix="/data-health", tags=["data-health"])


@router.get("")
async def list_issues(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await data_health.issues(db, user.household_id)


@router.post("/fixes")
async def suggest_fixes(user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    return await data_health.suggest_fixes(db, user.household_id)
