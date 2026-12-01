"""Reconciliation agent: run it now (people only). The report lands in the approval queue."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_human_user
from app.models.user import User
from app.services import reconciliation

router = APIRouter(prefix="/reconciliation", tags=["reconciliation"])


@router.post("/run")
async def run_reconciliation(user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    return await reconciliation.reconcile(db, user.household_id)
