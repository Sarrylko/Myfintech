"""Document intake agent: status per document, and a button to run it.

GET  /document-intake?kind=financial|property   latest run for each document
POST /document-intake/run                        run (or re-run) on one document; people only
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user, get_human_user
from app.models.agent import DocumentIntake
from app.models.user import User
from app.services import document_intake, document_qa
from app.services.agent_control import ensure_running

router = APIRouter(prefix="/document-intake", tags=["document-intake"])


def _out(r: DocumentIntake) -> dict:
    return {
        "id": str(r.id), "doc_kind": r.doc_kind, "doc_id": str(r.doc_id), "status": r.status,
        "detected_type": r.detected_type, "summary": r.summary, "error": r.error,
        "proposal_id": str(r.proposal_id) if r.proposal_id else None, "attempts": r.attempts,
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }


@router.get("")
async def list_intakes(
    kind: str | None = Query(default=None, pattern="^(financial|property|business|lease)$"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = select(DocumentIntake).where(DocumentIntake.household_id == user.household_id)
    if kind:
        q = q.where(DocumentIntake.doc_kind == kind)
    rows = (await db.execute(q.order_by(DocumentIntake.created_at.desc()).limit(1000))).scalars().all()
    latest: dict[tuple[str, uuid.UUID], DocumentIntake] = {}
    for r in rows:
        latest.setdefault((r.doc_kind, r.doc_id), r)
    return [_out(r) for r in latest.values()]


class RunBody(BaseModel):
    kind: str
    document_id: uuid.UUID


@router.post("/run", status_code=202)
async def run_intake(body: RunBody, user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    await ensure_running(db, user.household_id)
    try:
        doc = await document_qa._load(db, user.household_id, body.kind, body.document_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except document_qa.DocumentQAError as e:
        raise HTTPException(422, str(e))
    if document_intake.intake_type(body.kind, getattr(doc.row, "category", None), doc.row) is None:
        raise HTTPException(422, "Intake reads pay stubs, W-2s and 1099s (Taxes → Documents), owner statements and "
                                 "new leases (property documents), signed leases and addendums (lease documents), "
                                 "and documents uploaded on an insurance policy.")
    running = (await db.execute(select(DocumentIntake).where(
        DocumentIntake.doc_kind == body.kind, DocumentIntake.doc_id == body.document_id,
        DocumentIntake.status.in_(("queued", "running"))))).scalars().first()
    if running:
        return _out(running)
    return _out(await document_intake.queue(db, user.household_id, body.kind, body.document_id,
                                            getattr(doc.row, "filename", None), source="You (Run intake)"))
