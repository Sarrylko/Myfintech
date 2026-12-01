"""Document intake for leases and insurance (step 3).

lease / signed_lease, addendum   a document on an existing lease → correct that lease, or, when it
                                  starts a new term (renewal), a new lease for the same tenant and unit
property / lease                  a lease for a property with no lease yet → create the lease (and tenant)
financial, on an insurance policy declarations page / renewal → update that policy

The local model reads the document (Hybrid AI). Everything becomes one document.intake proposal.
"""

import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.insurance import InsurancePolicy
from app.models.property import Property
from app.models.rental import Lease, Tenant, Unit
from app.services import document_qa
from app.services.document_intake import (
    BUILDERS, CENT, EXTRACTORS, SUPPORTED, IntakeError, _addr_key, _check, _date, _extract, _m, _num, _words,
)
from app.services.proposals import _lease

# ─── Leases ──────────────────────────────────────────────────────────────────

LEASE_PROMPT = """You read one residential lease document (a lease, renewal, extension or addendum) and
return its key terms as JSON. Return only this object:
{
  "document_kind": "lease" | "renewal" | "addendum" | "other",
  "landlord": string|null,
  "tenants": [string],
  "property_address": string|null, "unit": string|null,
  "lease_start": "YYYY-MM-DD"|null, "lease_end": "YYYY-MM-DD"|null, "move_in_date": "YYYY-MM-DD"|null,
  "monthly_rent": number|null, "security_deposit": number|null,
  "tenant_email": string|null, "tenant_phone": string|null
}
Rules:
- tenants: the people renting (not the landlord, manager or guarantor).
- lease_start / lease_end: the term THIS document sets. A renewal or extension often repeats the
  original lease's dates; use the NEW term's start and end, not the original ones.
- monthly_rent: the base monthly rent for that term. For an addendum, only the terms it changes;
  leave the rest null.
- Positive numbers without $ or commas. null when the document doesn't say. Don't guess."""

LEASE_TERM_FIELDS = ("monthly_rent", "deposit", "lease_start", "lease_end", "move_in_date")


def _lease_terms(data: dict) -> dict:
    return {"lease_start": _date(data.get("lease_start")), "lease_end": _date(data.get("lease_end")),
            "move_in_date": _date(data.get("move_in_date")), "monthly_rent": _num(data.get("monthly_rent")),
            "deposit": _num(data.get("security_deposit"))}


def _lease_term_checks(terms: dict, checks: list[dict]) -> None:
    if terms["lease_start"] and terms["lease_end"] and terms["lease_end"] <= terms["lease_start"]:
        raise IntakeError(f"The lease as read ends ({terms['lease_end']}) before it starts ({terms['lease_start']}); "
                          "nothing was proposed.")
    if terms["monthly_rent"] is not None and not (Decimal(100) <= terms["monthly_rent"] <= Decimal(50_000)):
        raise IntakeError(f"The monthly rent as read ({_m(terms['monthly_rent'])}) looks wrong; nothing was proposed.")
    if terms["lease_start"] and terms["lease_end"] and (terms["lease_end"] - terms["lease_start"]).days > 14 * 31:
        months = round((terms["lease_end"] - terms["lease_start"]).days / 30.44)
        checks.append(_check("term_length", False, f"The term as read is {months} months ({terms['lease_start']} to "
                                                   f"{terms['lease_end']}); a renewal's original start date may have "
                                                   "been read as the new one, so the start date is left as it is."))
    if terms["deposit"] and terms["monthly_rent"] and terms["deposit"] > terms["monthly_rent"] * 4:
        checks.append(_check("deposit", False, f"Deposit {_m(terms['deposit'])} is more than four months' rent; "
                                               "check it before approving."))


def _tenant_check(data: dict, tenant_name: str | None, checks: list[dict]) -> None:
    names = ", ".join(data.get("tenants") or [])
    if tenant_name and names:
        ok = bool(_words(names) & _words(tenant_name))
        checks.append(_check("tenant", ok, f"Tenant on the document ({names}) " +
                             ("matches" if ok else "doesn't match") + f" the app ({tenant_name})"))


def _address_check(data: dict, prop: Property, checks: list[dict]) -> None:
    if not data.get("property_address"):
        return
    num, words = _addr_key(data["property_address"])
    pnum, pwords = _addr_key(prop.address)
    ok = (num == pnum and bool(num)) or len(words & pwords) >= 2
    if not ok:
        checks.append(_check("address", False, f"The document's address ({data['property_address']}) doesn't look "
                                               f"like {prop.address}"))


def _update_item(lz: Lease, terms: dict, label: str) -> dict | None:
    current = {"monthly_rent": lz.monthly_rent, "deposit": lz.deposit, "lease_start": lz.lease_start,
               "lease_end": lz.lease_end, "move_in_date": lz.move_in_date}
    values = {f: v for f, v in terms.items() if v is not None and v != current[f]}
    if not values:
        return None
    return {"action_type": "lease.update", "label": label,
            "payload": {"lease_id": str(lz.id), **{f: str(v) for f, v in values.items()}}}


async def _lease_doc(db: AsyncSession, hh: uuid.UUID, doc: "document_qa._Doc", data: dict) -> dict:
    """A document uploaded on an existing lease."""
    lz, prop, tenant = await _lease(db, hh, doc.row.lease_id)
    terms = _lease_terms(data)
    checks: list[dict] = []
    _lease_term_checks(terms, checks)
    _tenant_check(data, tenant.name if tenant else None, checks)
    _address_check(data, prop, checks)
    kind = (data.get("document_kind") or "lease").lower()
    who = tenant.name if tenant else "tenant"
    items: list[dict] = []

    # The document may describe a different term than the lease it's attached to (an older lease
    # filed on the current one, say). Compare it with the lease on this unit that starts when it does.
    attached = lz
    if terms["lease_start"]:
        def near(a, b) -> bool:
            return a is not None and b is not None and abs((a - b).days) <= 5

        unit_leases = (await db.execute(select(Lease).where(Lease.unit_id == lz.unit_id))).scalars().all()
        scored = sorted(((near(x.lease_start, terms["lease_start"]) + near(x.lease_end, terms["lease_end"]),
                          x is attached, x) for x in unit_leases), key=lambda t: (t[0], t[1]), reverse=True)
        if scored and scored[0][0] > 0 and scored[0][2] is not attached:
            lz = scored[0][2]
            checks.append(_check("term", True, f"This document is for the term starting {lz.lease_start}, not the "
                                               f"lease it's filed on ({attached.lease_start}); compared with that term."))

    # An over-long term usually means a renewal's original start date was read as the new one:
    # don't move the start date (or treat it as a new or earlier term) on that reading
    if any(c["check"] == "term_length" for c in checks):
        terms = {**terms, "lease_start": None}

    earlier_term = (lz is attached and bool(terms["lease_start"]) and terms["lease_end"] is not None
                    and terms["lease_end"] < lz.lease_start)
    starts_new_term = lz is attached and bool(terms["lease_start"]) and (
        (lz.lease_end is not None and terms["lease_start"] > lz.lease_end) or
        (kind == "renewal" and terms["lease_start"] > lz.lease_start + timedelta(days=31)))
    if earlier_term:
        if terms["monthly_rent"] is None:
            raise IntakeError("This is an earlier term that isn't in the app, but its rent couldn't be read.")
        items.append({"action_type": "lease.create",
                      "label": f"Earlier term for {who}: {_m(terms['monthly_rent'])}/mo, "
                               f"{terms['lease_start']} to {terms['lease_end']}",
                      "payload": {"unit_id": str(lz.unit_id), "tenant_id": str(lz.tenant_id),
                                  "lease_start": terms["lease_start"].isoformat(),
                                  "lease_end": terms["lease_end"].isoformat(), "status": "ended",
                                  "monthly_rent": str(terms["monthly_rent"]),
                                  "deposit": str(terms["deposit"]) if terms["deposit"] is not None else None,
                                  "notes": f"From {doc.row.filename}"}})
        checks.append(_check("earlier", True, f"This document is an earlier term ({terms['lease_start']} to "
                                              f"{terms['lease_end']}) that isn't in the app; adding it as an ended "
                                              "lease keeps past rent and Schedule E history complete."))
        summary = f"Earlier lease for {who}: {terms['lease_start']} to {terms['lease_end']}"
    elif starts_new_term:
        if terms["monthly_rent"] is None:
            raise IntakeError("This looks like a new term, but the rent couldn't be read; nothing was proposed.")
        items.append({"action_type": "lease.create",
                      "label": f"New term for {who}: {_m(terms['monthly_rent'])}/mo from {terms['lease_start']}",
                      "payload": {"unit_id": str(lz.unit_id), "tenant_id": str(lz.tenant_id),
                                  "lease_start": terms["lease_start"].isoformat(),
                                  "lease_end": terms["lease_end"].isoformat() if terms["lease_end"] else None,
                                  "monthly_rent": str(terms["monthly_rent"]),
                                  "deposit": str(terms["deposit"] if terms["deposit"] is not None else lz.deposit)
                                  if (terms["deposit"] is not None or lz.deposit is not None) else None,
                                  "notes": f"From {doc.row.filename}"}})
        day_before = terms["lease_start"] - timedelta(days=1)
        if lz.lease_end is None or lz.lease_end > day_before:
            items.append({"action_type": "lease.update", "label": f"End the current term on {day_before}",
                          "payload": {"lease_id": str(lz.id), "lease_end": day_before.isoformat(), "status": "ended"}})
        summary = f"{kind.title()} for {who}: new term from {terms['lease_start']}"
    else:
        if kind == "addendum" and terms["monthly_rent"] is not None and terms["monthly_rent"] != lz.monthly_rent:
            checks.append(_check("rent_change", False, "The app keeps one rent per lease, so a rent change applies to "
                                                       "the whole term. If it starts mid-lease, end this lease and add "
                                                       "a new one from that date instead."))
        item = _update_item(lz, terms, f"{who}'s lease at {prop.address}")
        if item:
            items.append(item)
        summary = f"{kind.title()} for {who} at {prop.address}"
    return {"items": items, "skipped": [], "checks": checks,
            "title": f"{kind.title()}: {who} at {prop.address}"[:200],
            "rationale": f"Read from {doc.row.filename} by the local model and compared with the lease in the app.",
            "summary": summary + ("" if items else " — matches the lease in the app")}


async def _new_lease(db: AsyncSession, hh: uuid.UUID, doc: "document_qa._Doc", data: dict) -> dict:
    """A lease uploaded under a property (Property → Documents → Lease)."""
    prop = (await db.execute(select(Property).where(Property.id == doc.row.property_id,
                                                    Property.household_id == hh))).scalar_one()
    terms = _lease_terms(data)
    checks: list[dict] = []
    _lease_term_checks(terms, checks)
    _address_check(data, prop, checks)
    if terms["lease_start"] is None or terms["monthly_rent"] is None:
        raise IntakeError("Couldn't read the start date and monthly rent; nothing was proposed.")

    units = (await db.execute(select(Unit).where(Unit.property_id == prop.id))).scalars().all()
    unit = units[0] if len(units) == 1 else None
    if unit is None and data.get("unit"):
        want = _words(data["unit"])
        hits = [u for u in units if want & _words(u.unit_label)]
        unit = hits[0] if len(hits) == 1 else None
    if unit is None:
        raise IntakeError(f"{prop.address} has {len(units)} units and the lease doesn't say which; add the lease by "
                          "hand or upload it on the unit's lease." if units else
                          f"{prop.address} has no units in the app yet; add one first.")

    names = [n.strip() for n in data.get("tenants") or [] if n and n.strip()]
    if not names:
        raise IntakeError("Couldn't read the tenant's name; nothing was proposed.")
    tenants = (await db.execute(select(Tenant).where(Tenant.household_id == hh))).scalars().all()
    want = _words(" ".join(names))
    scored = sorted(((len(want & _words(t.name)), t) for t in tenants), key=lambda x: -x[0])
    existing = scored[0][1] if scored and scored[0][0] >= 2 else None

    # Already in the app? A lease on this unit starting within a few days → compare instead of create
    same = (await db.execute(select(Lease).where(
        Lease.unit_id == unit.id, Lease.lease_start.between(terms["lease_start"] - timedelta(days=5),
                                                           terms["lease_start"] + timedelta(days=5))))).scalars().first()
    who = existing.name if existing else " & ".join(names)
    if same:
        item = _update_item(same, terms, f"{who}'s lease at {prop.address}")
        return {"items": [item] if item else [], "skipped": [], "checks": checks,
                "title": f"Lease: {who} at {prop.address}"[:200],
                "rationale": f"Read from {doc.row.filename} by the local model. A lease starting "
                             f"{same.lease_start} is already in the app, so this corrects it rather than adding one.",
                "summary": f"Lease for {who} at {prop.address}" + ("" if item else " — matches the lease in the app")}

    payload = {"unit_id": str(unit.id), "lease_start": terms["lease_start"].isoformat(),
               "lease_end": terms["lease_end"].isoformat() if terms["lease_end"] else None,
               "move_in_date": terms["move_in_date"].isoformat() if terms["move_in_date"] else None,
               "monthly_rent": str(terms["monthly_rent"]),
               "deposit": str(terms["deposit"]) if terms["deposit"] is not None else None,
               "notes": f"From {doc.row.filename}"}
    if existing:
        payload["tenant_id"] = str(existing.id)
        checks.append(_check("tenant", True, f"Uses the existing tenant {existing.name}."))
    else:
        payload.update({"tenant_name": " & ".join(names)[:255], "tenant_email": data.get("tenant_email") or None,
                        "tenant_phone": data.get("tenant_phone") or None})
    return {"items": [{"action_type": "lease.create",
                       "label": f"New lease for {who}: {_m(terms['monthly_rent'])}/mo from {terms['lease_start']}",
                       "payload": payload}],
            "skipped": [], "checks": checks,
            "title": f"New lease: {who} at {prop.address}"[:200],
            "rationale": f"Read from {doc.row.filename} by the local model.",
            "summary": f"New lease for {who} at {prop.address} ({unit.unit_label})"}


# ─── Insurance ───────────────────────────────────────────────────────────────

INSURANCE_PROMPT = """You read one insurance document (declarations page, renewal or policy summary) and
return its key terms as JSON. Return only this object:
{
  "provider": string|null, "policy_number": string|null, "named_insured": string|null,
  "effective_date": "YYYY-MM-DD"|null, "expiration_date": "YYYY-MM-DD"|null,
  "term_premium": number|null, "term_months": number|null,
  "coverage_amount": number|null, "deductible": number|null
}
Rules:
- term_premium: the total premium for the policy term (not a monthly installment), term_months its length.
- coverage_amount: the main limit. Home: dwelling (Coverage A). Renters: personal property. Life: death
  benefit. Umbrella: liability limit. Auto or anything with several equal limits: null.
- deductible: the main (all-perils / collision) deductible; null if there are several.
- Positive numbers without $ or commas. null when the document doesn't say. Don't calculate."""

PER_YEAR = {"monthly": 12, "quarterly": 4, "semi_annual": 2, "annual": 1}


def _months_between(a: date, b: date) -> int:
    return round(((b - a).days) / 30.44)


async def _insurance(db: AsyncSession, hh: uuid.UUID, doc: "document_qa._Doc", data: dict) -> dict:
    pol = (await db.execute(select(InsurancePolicy).where(InsurancePolicy.id == doc.row.insurance_policy_id,
                                                          InsurancePolicy.household_id == hh))).scalar_one_or_none()
    if pol is None:
        raise IntakeError("The insurance policy this document was uploaded on no longer exists.")
    checks: list[dict] = []
    values: dict[str, str] = {}
    start, end = _date(data.get("effective_date")), _date(data.get("expiration_date"))
    if start and end and end <= start:
        raise IntakeError("The policy dates as read are backwards; nothing was proposed.")

    provider = data.get("provider")
    if provider and not (_words(provider) & _words(pol.provider)):
        checks.append(_check("provider", False, f"The document is from {provider}; the policy in the app is with "
                                                f"{pol.provider}. Check it was uploaded on the right policy."))
    number = (data.get("policy_number") or "").strip()
    norm = lambda s: "".join(ch for ch in (s or "").upper() if ch.isalnum())  # noqa: E731
    if number and norm(number) != norm(pol.policy_number):
        values["policy_number"] = number[:100]
        if pol.policy_number:
            checks.append(_check("policy_number", False, f"Policy number differs ({pol.policy_number} in the app, "
                                                         f"{number} on the document): a new policy, or renewed under "
                                                         "a new number?"))

    if start:
        values["start_date"] = start.isoformat()
    if end:
        values["renewal_date"] = end.isoformat()
        if end < date.today():
            checks.append(_check("expired", False, f"This document's term ended on {end}; a newer one may exist."))

    total = _num(data.get("term_premium"))
    months = int(_num(data.get("term_months")) or 0) or (_months_between(start, end) if start and end else 0)
    if total:
        if months not in (1, 3, 6, 12):
            checks.append(_check("term", False, f"Couldn't tell the policy term ({months or 'unknown'} months); "
                                                "assumed 12."))
            months = 12
        freq = pol.premium_frequency or "annual"
        if freq == "one_time":
            amount = total
        else:
            amount = (total * Decimal(12) / Decimal(months) / Decimal(PER_YEAR.get(freq, 1)))
        values["premium_amount"] = str(amount.quantize(CENT, rounding=ROUND_HALF_UP))
        checks.append(_check("premium", True, f"Premium {_m(total)} for {months} months, shown "
                                              f"{freq.replace('_', '-')} as {_m(Decimal(values['premium_amount']))} "
                                              "(how the policy is set up in the app)."))
    for field in ("coverage_amount", "deductible"):
        v = _num(data.get(field))
        if v is not None:
            values[field] = str(v)

    if not values:
        raise IntakeError("Couldn't read any premium, coverage, deductible or dates from this document.")
    label = f"{pol.provider} {pol.policy_type.replace('_', ' ')} policy"
    return {"items": [{"action_type": "insurance.policy.update", "label": label,
                       "payload": {"policy_id": str(pol.id), **values}}],
            "skipped": [], "checks": checks,
            "title": f"Insurance: {label}" + (f" (term to {end})" if end else ""),
            "rationale": f"Read from {doc.row.filename} by the local model and compared with the policy in the app.",
            "summary": f"{label}" + (f", term {start} to {end}" if start and end else "")}


# ─── Registration ────────────────────────────────────────────────────────────

SUPPORTED[("lease", "signed_lease")] = "lease"
SUPPORTED[("lease", "addendum")] = "lease"
SUPPORTED[("property", "lease")] = "new_lease"
_lease_extract = lambda text, images, doc=None: _extract(LEASE_PROMPT, text, images)  # noqa: E731
EXTRACTORS["lease"] = _lease_extract
EXTRACTORS["new_lease"] = _lease_extract
EXTRACTORS["insurance"] = lambda text, images, doc=None: _extract(INSURANCE_PROMPT, text, images)
BUILDERS["lease"] = _lease_doc
BUILDERS["new_lease"] = _new_lease
BUILDERS["insurance"] = _insurance
