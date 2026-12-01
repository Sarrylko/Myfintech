"""Answer a question about one stored document with the local model.

This is the Hybrid AI boundary for documents: a cloud agent asks a question, the
local model reads the raw file on the home network, and only its short answer
goes back. The file and its full text never leave.
"""

import asyncio
import base64
import io
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.business_document import BusinessDocument
from app.models.financial_document import FinancialDocument
from app.models.property import PropertyDocument
from app.models.rental import LeaseDocument
from app.services import local_llm
from app.services.pdf_extractor import extract_pdf_text

KINDS = ("financial", "property", "business", "lease")
MAX_TEXT_CHARS = 48_000      # ≈12k tokens, fits the 16k context with room for the answer
MAX_VISION_PAGES = 4
IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")

SYSTEM_PROMPT = """You answer one question about one household financial document.
Rules:
- Use only the document. If it doesn't contain the answer, say so plainly.
- Answer briefly: just the facts asked for (amounts, dates, names, short lists).
- Never copy the document out, and don't include details that weren't asked for.
- Never give full SSNs, account, routing or policy numbers; at most the last 4 digits."""


class DocumentQAError(ValueError):
    pass


@dataclass
class _Doc:
    row: Any
    path: Path
    meta: dict[str, Any]


async def _load(db: AsyncSession, household_id: uuid.UUID, kind: str, doc_id: uuid.UUID) -> _Doc:
    upload = Path(settings.upload_dir)
    if kind == "financial":
        row = (await db.execute(select(FinancialDocument).where(
            FinancialDocument.id == doc_id, FinancialDocument.household_id == household_id))).scalar_one_or_none()
        base = upload / "financial" / str(household_id)
        extra = lambda r: {"document_type": r.document_type, "year": r.reference_year}  # noqa: E731
    elif kind == "property":
        row = (await db.execute(select(PropertyDocument).where(
            PropertyDocument.id == doc_id, PropertyDocument.household_id == household_id))).scalar_one_or_none()
        base = upload / "properties" / str(row.property_id) if row else upload
        extra = lambda r: {"category": r.category, "property_id": str(r.property_id)}  # noqa: E731
    elif kind == "business":
        row = (await db.execute(select(BusinessDocument).where(
            BusinessDocument.id == doc_id, BusinessDocument.household_id == household_id))).scalar_one_or_none()
        base = upload / "business" / str(row.entity_id) if row else upload
        extra = lambda r: {"category": r.category, "entity_id": str(r.entity_id)}  # noqa: E731
    elif kind == "lease":
        row = (await db.execute(select(LeaseDocument).where(
            LeaseDocument.id == doc_id, LeaseDocument.household_id == household_id))).scalar_one_or_none()
        base = upload / "leases" / str(row.lease_id) if row else upload
        extra = lambda r: {"category": r.category, "lease_id": str(r.lease_id)}  # noqa: E731
    else:
        raise DocumentQAError(f"kind must be one of {list(KINDS)}")
    if row is None:
        raise LookupError("Document not found")

    base = base.resolve()
    path = (base / row.stored_filename).resolve()
    if not str(path).startswith(str(base) + "/"):
        raise DocumentQAError("Invalid document path")
    meta = {"kind": kind, "id": str(row.id), "filename": row.filename, **extra(row)}
    return _Doc(row=row, path=path, meta=meta)


def _page_images(path: Path) -> tuple[list[str], int]:
    """First pages as base64 PNGs, plus the total page count."""
    import pdfplumber

    out = []
    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages[:MAX_VISION_PAGES]:
            buf = io.BytesIO()
            page.to_image(resolution=150).original.save(buf, format="PNG")
            out.append(base64.standard_b64encode(buf.getvalue()).decode())
        return out, len(pdf.pages)


async def ask(db: AsyncSession, household_id: uuid.UUID, kind: str, doc_id: uuid.UUID,
              question: str) -> dict[str, Any]:
    doc = await _load(db, household_id, kind, doc_id)
    if not doc.path.exists():
        raise LookupError("File not found on disk")

    text = getattr(doc.row, "extracted_text", None)
    if not text and doc.row.content_type == "application/pdf":
        text = await asyncio.to_thread(extract_pdf_text, str(doc.path))

    truncated = False
    if text:
        truncated = len(text) > MAX_TEXT_CHARS
        user = f"Document: {doc.row.filename}\n\n{text[:MAX_TEXT_CHARS]}\n\nQuestion: {question}"
        answer = await local_llm.chat(
            [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}],
            num_ctx=16384)
        model = settings.local_llm_model
    elif doc.row.content_type == "application/pdf" or doc.row.content_type in IMAGE_TYPES:
        # Scanned PDF or photo: the local vision model reads the page images
        if doc.row.content_type == "application/pdf":
            images, pages = await asyncio.to_thread(_page_images, doc.path)
            truncated = pages > MAX_VISION_PAGES
        else:
            images = [base64.standard_b64encode(await asyncio.to_thread(doc.path.read_bytes)).decode()]
        answer = await local_llm.chat(
            [{"role": "system", "content": SYSTEM_PROMPT},
             {"role": "user", "content": f"Question: {question}", "images": images}],
            model=settings.local_vision_model, num_ctx=16384)
        model = settings.local_vision_model
    else:
        raise DocumentQAError(f"Can't read {doc.row.content_type} files")

    return {
        "document": doc.meta,
        "question": question,
        "answer": answer.strip(),
        "model": model,
        "read_by": "local model on the home network",
        "partial_document": truncated,
    }
