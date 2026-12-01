"""Golden document set: the household's real documents with their approved readings as the
expected answers, re-read whenever the local model (or the intake code) changes.

    python -m app.services.golden record   # save approved readings as expected answers
    python -m app.services.golden check    # re-read every document and compare

The expected answers live in {upload_dir}/.golden/expected.json, next to the documents on the
home server, never in git. `check` needs the local model (GPU PC on) and exits non-zero on any
difference. scripts/golden.sh runs it from the PC.
"""

import asyncio
import json
import sys
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent import AgentProposal, DocumentIntake
from app.services import document_intake as di
from app.services import document_qa

GOLDEN_FILE = Path(settings.upload_dir) / ".golden" / "expected.json"
APPROVED = ("applied",)


def _n(v) -> str | None:
    d = di._num(v)
    return None if d is None else f"{d:.2f}"


def key_figures(dtype: str, data: dict) -> dict:
    """The figures that matter for each document type, normalised for comparison."""
    if dtype == "paystub":
        cur, ytd = di._stub_values(data)
        return {"pay_date": data.get("pay_date"), "gross_current": _n(cur["gross_pay"]),
                "gross_ytd": _n(ytd["gross_pay"]), "federal_tax_ytd": _n(ytd["federal_income_tax"]),
                "net_ytd": _n(ytd["net_pay"])}
    if dtype == "w2":
        return {**{k: _n(data.get(k)) for k in ("box1_wages", "box2_federal_tax", "box3_ss_wages", "box4_ss_tax",
                                                "box5_medicare_wages", "box6_medicare_tax")},
                "box12": sorted(f"{str(r.get('code')).upper()}={_n(r.get('amount'))}" for r in data.get("box12") or [])}
    if dtype == "1099":
        out = {"tax_year": data.get("tax_year")}
        for sec, fields in (("int", ("interest",)), ("div", ("ordinary_dividends", "qualified_dividends")),
                            ("r", ("gross_distribution", "taxable_amount"))):
            for f in fields:
                v = _n((data.get(sec) or {}).get(f))
                if v and v != "0.00":
                    out[f"{sec}.{f}"] = v
        return out
    if dtype == "owner_statement":
        lines = [x for s in data.get("properties") or [] for x in s.get("lines") or []]
        return {"payouts": sorted(f"{x.get('date')}={_n(x.get('amount'))}" for x in lines if x.get("kind") == "owner_payout"),
                "rent_lines": sum(1 for x in lines if x.get("kind") == "rent"),
                "rent_total": _n(sum((di._num(x.get("amount")) or Decimal(0)) for x in lines if x.get("kind") == "rent"))}
    if dtype in ("lease", "new_lease"):
        return {k: (data.get(k) if "date" in k or k.startswith("lease_") else _n(data.get(k)))
                for k in ("lease_start", "lease_end", "monthly_rent", "security_deposit")}
    if dtype == "insurance":
        return {k: _n(data.get(k)) if k not in ("effective_date", "expiration_date") else data.get(k)
                for k in ("term_premium", "coverage_amount", "deductible", "effective_date", "expiration_date")}
    return {}


async def record(db: AsyncSession) -> list[dict]:
    """Expected answers from documents whose reading was approved (or matched the app)."""
    rows = (await db.execute(
        select(DocumentIntake, AgentProposal.status).outerjoin(AgentProposal, AgentProposal.id == DocumentIntake.proposal_id)
        .where(DocumentIntake.extracted.isnot(None), DocumentIntake.detected_type.isnot(None))
        .order_by(DocumentIntake.created_at))).all()
    latest = {}
    for run, pstatus in rows:
        ok = run.status == "no_changes" or (run.status == "proposed" and pstatus in APPROVED)
        if ok:
            latest[(run.doc_kind, run.doc_id)] = run
    cases = []
    for (kind, doc_id), run in latest.items():
        figs = key_figures(run.detected_type, run.extracted)
        if figs:
            cases.append({"household_id": str(run.household_id), "kind": kind, "doc_id": str(doc_id),
                          "type": run.detected_type, "expected": figs})
    GOLDEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN_FILE.write_text(json.dumps({"recorded": datetime.now(timezone.utc).isoformat(), "cases": cases}, indent=1))
    return cases


async def check(db: AsyncSession) -> list[dict]:
    """Re-read every golden document and compare its key figures with the expected answers."""
    cases = json.loads(GOLDEN_FILE.read_text())["cases"]
    results = []
    for c in cases:
        try:
            doc = await document_qa._load(db, uuid.UUID(c["household_id"]), c["kind"], uuid.UUID(c["doc_id"]))
            text, images = await di._read(doc)
            token = await di.use_facts(db, uuid.UUID(c["household_id"]), c["type"])   # as a live intake run
            try:
                data = await di.EXTRACTORS[c["type"]](text, images, doc)
            finally:
                di.PROMPT_FACTS.reset(token)
            got = key_figures(c["type"], data)
            diffs = {k: {"expected": v, "got": got.get(k)} for k, v in c["expected"].items() if got.get(k) != v}
            results.append({"doc": doc.row.filename, "type": c["type"], "ok": not diffs, "diffs": diffs})
        except Exception as e:  # noqa: BLE001 — report and carry on
            results.append({"doc": c["doc_id"], "type": c["type"], "ok": False, "diffs": {"error": str(e)[:200]}})
    return results


async def _main(cmd: str) -> int:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(settings.database_url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            if cmd == "record":
                cases = await record(db)
                print(f"Recorded {len(cases)} golden document(s) in {GOLDEN_FILE}")
                for c in cases:
                    print(f"  {c['type']:16} {c['doc_id']}")
                return 0
            results = await check(db)
    finally:
        await engine.dispose()
    for r in results:
        print(f"{'PASS' if r['ok'] else 'FAIL'}  {r['type']:16} {r['doc']}")
        for k, d in r["diffs"].items():
            print(f"        {k}: {d}")
    failed = sum(1 for r in results if not r["ok"])
    print(f"{len(results) - failed}/{len(results)} golden documents read the same as when they were approved")
    return 1 if failed else 0


if __name__ == "__main__":
    import app.main  # noqa: F401  (registers every model)
    sys.exit(asyncio.run(_main(sys.argv[1] if len(sys.argv) > 1 else "check")))
