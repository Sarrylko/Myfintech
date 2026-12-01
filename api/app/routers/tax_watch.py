"""Tax watcher: run it now (people only). A report lands in the approval queue only if there's news."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_human_user
from app.models.user import User
from app.services import tax_watcher

router = APIRouter(prefix="/tax-watch", tags=["tax-watch"])


@router.post("/run")
async def run_tax_watch(user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    return await tax_watcher.watch(db, user.household_id)
