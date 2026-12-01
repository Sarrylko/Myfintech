"""Categorizer agent: start a run (people only). Suggestions land in the approval queue."""

from datetime import date, timedelta

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.core.deps import get_human_user
from app.models.user import User
from app.services.categorizer import run_categorizer

router = APIRouter(prefix="/categorizer", tags=["categorizer"])


class RunBody(BaseModel):
    since: date | None = None   # default: the last 45 days


@router.post("/run", status_code=202)
async def start_categorizer(body: RunBody | None = None, user: User = Depends(get_human_user)):
    since = (body.since if body and body.since else date.today() - timedelta(days=45))
    run_categorizer.delay(str(user.household_id), since.isoformat())
    return {"queued": True, "since": since.isoformat()}
