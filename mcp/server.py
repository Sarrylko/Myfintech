"""MyFinTech MCP server: the household's finances as tools any MCP client can use.

It holds no credentials. Every request must carry an agent key
(`Authorization: Bearer mft_…`, created under the AI Agents page), which
is forwarded to the API on each call, so the API's checks are the only ones
that matter: a key reads what its user can read, and can only *propose*
changes — a person approves them in the app before anything is written.

Run:  uvicorn server:app --host 0.0.0.0 --port 8000
Env:  API_BASE (default http://api:8000/api/v1)
"""

import json
import os
from datetime import date
from typing import Any

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

API_BASE = os.environ.get("API_BASE", "http://api:8000/api/v1").rstrip("/")
MAX_CHARS = int(os.environ.get("MCP_MAX_RESULT_CHARS", "60000"))

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
PROPOSE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)

mcp = MCPServer(
    name="MyFinTech",
    title="MyFinTech household finances",
    version="1.0.0",
    instructions=(
        "Household finance data: accounts, transactions, rentals, taxes, investments, retirement, insurance. "
        "All money values are strings in the account's currency (USD unless noted). "
        "You can read freely. You cannot change data: to suggest a change, call a propose_* tool. It creates "
        "a proposal that a person reviews and approves in the app (the AI Agents page). Explain your "
        "reasoning in the rationale and never propose the same change twice; check list_proposals first. "
        "Use list_properties, list_leases, list_categories and list_household_members to find the ids that "
        "propose_* tools need. "
        "Raw documents stay on the home network: to learn something from a paystub, W-2, statement or "
        "lease, call ask_document with a specific question; the household's local model reads the file "
        "and returns only the answer."
    ),
)

_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        # ask_document can wait on the local model loading (~1 min) plus reading a long document
        _client = httpx.AsyncClient(base_url=API_BASE, timeout=httpx.Timeout(240.0))
    return _client


def _auth(ctx: Context) -> str:
    auth = (ctx.headers or {}).get("authorization", "")
    if not auth.lower().startswith("bearer mft_"):
        raise ToolError("Missing agent key: send 'Authorization: Bearer mft_…' (create one in the AI Agents page)")
    return auth


def _clean(params: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in (params or {}).items():
        if v is None:
            continue
        out[k] = v.isoformat() if isinstance(v, date) else v
    return out


async def _api(ctx: Context, method: str, path: str, params: dict | None = None, body: dict | None = None) -> Any:
    resp = await _http().request(method, path, params=_clean(params), json=body, headers={"Authorization": _auth(ctx)})
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail")
        except Exception:
            detail = resp.text[:500]
        raise ToolError(f"API {resp.status_code}: {detail}")
    return None if resp.status_code == 204 else resp.json()


def _fit(data: Any, note: str = "") -> Any:
    """One JSON object per result (lists become {count, items}), trimmed to fit the model's context."""
    text = json.dumps(data, default=str)
    if isinstance(data, list):
        if len(text) <= MAX_CHARS:
            return {"count": len(data), "items": data}
        keep = max(1, int(len(data) * MAX_CHARS / len(text)))
        return {"count": len(data), "items": data[:keep], "truncated": True,
                "note": note or "Result trimmed; narrow the request (dates, filters) to see more."}
    if len(text) <= MAX_CHARS:
        return data
    return {"truncated": True, "note": note or "Result too large; narrow the request.",
            "preview": text[:MAX_CHARS]}


# ─── Household & accounts ────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
async def list_household_members(ctx: Context) -> Any:
    """People in the household (ids are needed for W-2 / salary proposals)."""
    return _fit(await _api(ctx, "GET", "/users/household/members"))


@mcp.tool(annotations=READ)
async def list_accounts(ctx: Context) -> Any:
    """All bank, credit, investment, loan and manual accounts with balances."""
    return _fit(await _api(ctx, "GET", "/accounts/"))


@mcp.tool(annotations=READ)
async def get_account_sync_health(ctx: Context) -> Any:
    """Which bank/brokerage connections are stale or failing."""
    return _fit(await _api(ctx, "GET", "/accounts/sync-health"))


@mcp.tool(annotations=READ)
async def get_net_worth_history(ctx: Context, days: int = 365) -> Any:
    """Daily net worth snapshots (cash, investments, real estate, debts) for the last `days` days."""
    return _fit(await _api(ctx, "GET", "/networth/snapshots", {"days": days}))


@mcp.tool(annotations=READ)
async def get_cash_flow(ctx: Context, year: int | None = None, month: int | None = None,
                        start_date: date | None = None, end_date: date | None = None) -> Any:
    """Income → taxes/savings/spending flows (the Sankey data) for a month, a year, or a date range."""
    return _fit(await _api(ctx, "GET", "/analytics/sankey",
                           {"year": year, "month": month, "start_date": start_date, "end_date": end_date,
                            "annual": month is None and year is not None and not start_date}))


# ─── Transactions, categories, budgets ───────────────────────────────────────

@mcp.tool(annotations=READ)
async def search_transactions(ctx: Context, start_date: date | None = None, end_date: date | None = None,
                              text: str | None = None, min_amount: float | None = None,
                              max_amount: float | None = None, category: str | None = None,
                              limit: int = 100) -> Any:
    """Find transactions. `text` matches name or merchant (case-insensitive); amounts are positive for
    money out and negative for money in; `category` matches the category name. Newest first."""
    rows = await _api(ctx, "GET", "/accounts/transactions",
                      {"start_date": start_date, "end_date": end_date, "limit": 5000})
    names = {c["id"]: c["name"] for c in await _api(ctx, "GET", "/categories/")}
    needle = (text or "").lower()
    cat = (category or "").lower()
    out = []
    for t in rows:
        amt = float(t.get("amount") or 0)
        category_name = names.get(t.get("custom_category_id")) or t.get("plaid_category") or "Uncategorized"
        if needle and needle not in f"{t.get('name') or ''} {t.get('merchant_name') or ''}".lower():
            continue
        if min_amount is not None and amt < min_amount:
            continue
        if max_amount is not None and amt > max_amount:
            continue
        if cat and cat not in category_name.lower():
            continue
        out.append({
            "id": t["id"], "date": str(t["date"])[:10], "amount": t["amount"], "name": t["name"],
            "merchant": t.get("merchant_name"), "category": category_name,
            "category_id": t.get("custom_category_id"), "account_id": t.get("account_id"),
            "pending": t.get("pending"), "has_splits": t.get("has_splits"), "notes": t.get("notes"),
            "is_transfer": t.get("is_transfer"), "is_rental_income": t.get("is_rental_income"),
            "is_property_expense": t.get("is_property_expense"), "is_business": t.get("is_business"),
        })
    shown = out[: max(1, min(limit, 1000))]
    fitted = _fit(shown)
    return {"count": len(out), "shown": len(fitted["items"]), "truncated": fitted.get("truncated", False),
            "transactions": fitted["items"]}


@mcp.tool(annotations=READ)
async def list_categories(ctx: Context) -> Any:
    """Spending/income categories with ids (needed for propose_categorize_transactions)."""
    return _fit(await _api(ctx, "GET", "/categories/"))


@mcp.tool(annotations=READ)
async def list_budgets(ctx: Context, year: int | None = None, month: int | None = None) -> Any:
    """Budgets and how much of each has been spent."""
    return _fit(await _api(ctx, "GET", "/budgets/", {"year": year, "month": month}))


@mcp.tool(annotations=READ)
async def list_recurring_payments(ctx: Context) -> Any:
    """Detected and confirmed recurring bills and subscriptions."""
    return _fit(await _api(ctx, "GET", "/recurring/"))


# ─── Properties & rentals ────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
async def list_properties(ctx: Context) -> Any:
    """Properties (home and rentals) with ids, values and owning entity."""
    return _fit(await _api(ctx, "GET", "/properties/"))


@mcp.tool(annotations=READ)
async def get_property_report(ctx: Context, property_id: str, year: int | None = None) -> Any:
    """One property's income, expenses, NOI and cash flow for a year."""
    return _fit(await _api(ctx, "GET", f"/reports/property/{property_id}", {"year": year}))


@mcp.tool(annotations=READ)
async def get_rental_portfolio_report(ctx: Context, year: int | None = None) -> Any:
    """All properties' income, expenses and returns side by side for a year."""
    return _fit(await _api(ctx, "GET", "/reports/portfolio", {"year": year}))


@mcp.tool(annotations=READ)
async def list_leases(ctx: Context, status: str | None = None) -> Any:
    """Leases with tenant, unit, dates, rent and deposit. status: active | ended."""
    return _fit(await _api(ctx, "GET", "/leases/", {"status": status}))


@mcp.tool(annotations=READ)
async def list_tenants(ctx: Context) -> Any:
    """Tenants and their contact details."""
    return _fit(await _api(ctx, "GET", "/tenants/"))


@mcp.tool(annotations=READ)
async def list_lease_payments(ctx: Context, lease_id: str) -> Any:
    """Rent payments recorded against a lease."""
    return _fit(await _api(ctx, "GET", f"/leases/{lease_id}/payments"))


@mcp.tool(annotations=READ)
async def list_property_expenses(ctx: Context, property_id: str, year: int | None = None) -> Any:
    """A property's expenses (repairs, fees, capex…), optionally for one year."""
    rows = await _api(ctx, "GET", f"/properties/{property_id}/expenses")
    if year:
        rows = [r for r in rows if str(r.get("expense_date", "")).startswith(str(year))]
    return _fit(rows)


@mcp.tool(annotations=READ)
async def list_property_costs(ctx: Context, property_id: str) -> Any:
    """A property's recurring costs: property tax, insurance, HOA."""
    return _fit(await _api(ctx, "GET", f"/properties/{property_id}/costs"))


@mcp.tool(annotations=READ)
async def list_loans(ctx: Context) -> Any:
    """Mortgages and other loans with balances, rates and payments."""
    return _fit(await _api(ctx, "GET", "/loans"))


# ─── Tax ─────────────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
async def get_tax_projection(ctx: Context, year: int | None = None) -> Any:
    """Projected federal + state tax for the year: income, deductions, tax, withholding, refund/owed,
    safe harbor, brackets, and the data gaps that limit accuracy."""
    return _fit(await _api(ctx, "GET", "/tax/projection", {"year": year}))


@mcp.tool(annotations=READ)
async def get_tax_opportunities(ctx: Context, year: int | None = None) -> Any:
    """Ranked ways to lower this year's tax, with estimated savings."""
    return _fit(await _api(ctx, "GET", "/tax/opportunities", {"year": year}))


@mcp.tool(annotations=READ)
async def get_tax_checklist(ctx: Context, year: int | None = None) -> Any:
    """Tax documents expected for the year and which are still missing."""
    return _fit(await _api(ctx, "GET", "/tax/checklist", {"year": year}))


@mcp.tool(annotations=READ)
async def get_tax_profile(ctx: Context, year: int | None = None) -> Any:
    """Filing status, dependents, prior-year AGI/tax and other tax settings."""
    return _fit(await _api(ctx, "GET", "/tax/profile", {"year": year}))


@mcp.tool(annotations=READ)
async def get_rental_tax_export(ctx: Context, year: int) -> Any:
    """Schedule E style rental income and expenses per property for a tax year."""
    return _fit(await _api(ctx, "GET", "/reports/tax-export", {"year": year}))


@mcp.tool(annotations=READ)
async def get_salary_withholdings(ctx: Context, year: int | None = None) -> Any:
    """Full-year W-2 figures per person (wages, withholding, 401k, HSA…)."""
    return _fit(await _api(ctx, "GET", "/salary/withholdings", {"year": year}))


# ─── Investments ─────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
async def get_investment_tax_summary(ctx: Context, year: int | None = None) -> Any:
    """Realized gains/losses, tax-loss harvest candidates (with wash-sale dates), tax location and fees."""
    return _fit(await _api(ctx, "GET", "/investments/tax", {"year": year}))


@mcp.tool(annotations=READ)
async def get_holdings(ctx: Context, account_ids: list[str] | None = None) -> Any:
    """Positions (ticker, quantity, value, cost basis) in the given investment accounts, or all of them."""
    if not account_ids:
        accounts = await _api(ctx, "GET", "/accounts/")
        account_ids = [a["id"] for a in accounts if a.get("type") == "investment"]
    if not account_ids:
        return _fit([])
    return _fit(await _api(ctx, "GET", "/accounts/holdings", {"account_ids": account_ids}))


@mcp.tool(annotations=READ)
async def get_dividend_summary(ctx: Context) -> Any:
    """Dividend income received and projected."""
    return _fit(await _api(ctx, "GET", "/investments/dividends"))


@mcp.tool(annotations=READ)
async def get_investment_history(ctx: Context, days: int = 365) -> Any:
    """Portfolio value over time, growth and drawdowns."""
    return _fit(await _api(ctx, "GET", "/investments/history", {"days": days}))


# ─── Planning, insurance, entities, documents ────────────────────────────────

@mcp.tool(annotations=READ)
async def get_retirement_projection(ctx: Context) -> Any:
    """Retirement readiness: projected savings, income need, scenarios and success rate."""
    return _fit(await _api(ctx, "GET", "/retirement/projection"))


@mcp.tool(annotations=READ)
async def list_goals(ctx: Context) -> Any:
    """Savings goals and progress."""
    return _fit(await _api(ctx, "GET", "/goals/"))


@mcp.tool(annotations=READ)
async def list_insurance_policies(ctx: Context, active_only: bool = True) -> Any:
    """Insurance policies (home, auto, life, umbrella…) with coverage, premiums and renewal dates."""
    return _fit(await _api(ctx, "GET", "/insurance/", {"is_active": True if active_only else None}))


@mcp.tool(annotations=READ)
async def list_business_entities(ctx: Context) -> Any:
    """LLCs and trusts as a tree, with ownership and what each holds."""
    return _fit(await _api(ctx, "GET", "/business-entities/tree"))


@mcp.tool(annotations=READ)
async def list_financial_documents(ctx: Context, year: int | None = None, document_type: str | None = None) -> Any:
    """Stored financial documents (W-2s, 1099s, statements…) and their metadata."""
    return _fit(await _api(ctx, "GET", "/financial-documents", {"year": year, "document_type": document_type}))


@mcp.tool(annotations=READ)
async def list_documents(ctx: Context, kind: str, parent_id: str) -> Any:
    """Documents attached to one property, business entity or lease (metadata only).
    kind: property | business | lease; parent_id is that property's, entity's or lease's id.
    For W-2s, 1099s and statements use list_financial_documents."""
    paths = {"property": "/properties/{}/documents", "business": "/business-entities/{}/documents",
             "lease": "/leases/{}/documents"}
    if kind not in paths:
        raise ToolError(f"kind must be one of {sorted(paths)}")
    return _fit(await _api(ctx, "GET", paths[kind].format(parent_id)))


@mcp.tool(annotations=READ)
async def ask_document(ctx: Context, kind: str, document_id: str, question: str) -> Any:
    """Ask a question about one stored document (paystub, W-2, 1099, statement, lease,
    deed, insurance policy…). The household's LOCAL model reads the file on the home
    network and returns only a short answer; the document itself never leaves.
    kind: financial | property | business | lease. Ask for exactly what you need,
    e.g. "Box 1 wages and Box 2 federal withholding". Takes up to a minute if the model
    has to load. Fails with 503 when the GPU PC is off."""
    return await _api(ctx, "POST", "/ai/ask-document",
                      body={"kind": kind, "document_id": document_id, "question": question})


@mcp.tool(annotations=READ)
async def get_data_health(ctx: Context) -> Any:
    """What's missing or inconsistent in the household's data right now (properties, leases, tax
    inputs), with severity. Fixing the data makes an item disappear."""
    return _fit(await _api(ctx, "GET", "/data-health"))


@mcp.tool(annotations=READ)
async def list_events(ctx: Context, status: str | None = None, limit: int = 50) -> Any:
    """Recent events (accounts synced, documents uploaded, owner statements read, rule or lease
    changes approved) and which built-in agents each one started. status: pending, done, skipped
    or failed."""
    params: dict[str, Any] = {"limit": max(1, min(limit, 200))}
    if status:
        params["status"] = status
    return _fit(await _api(ctx, "GET", "/agent/events", params=params))


@mcp.tool(annotations=READ)
async def list_facts(ctx: Context, include_archived: bool = False) -> Any:
    """Household facts: rules and decisions the household has made that every agent must follow
    (e.g. how rent is recorded, which income counts as salary, approval rules for a property's
    manager). Read these before proposing changes. A fact may apply to one property or only some
    agents."""
    return _fit(await _api(ctx, "GET", "/facts", params={"status": "all" if include_archived else "active"}))


@mcp.tool(annotations=READ)
async def get_ai_status(ctx: Context) -> Any:
    """Whether the local model (GPU PC) and the document search index are online."""
    return await _api(ctx, "GET", "/ai/status")


# ─── Proposals (a person approves before anything changes) ───────────────────

@mcp.tool(annotations=READ)
async def list_proposals(ctx: Context, status: str | None = "pending") -> Any:
    """Changes already proposed. status: pending | applied | rejected | failed | reverted (None for all)."""
    return _fit(await _api(ctx, "GET", "/agent/proposals", {"status": status}))


async def _propose(ctx: Context, action_type: str, title: str, rationale: str, payload: dict) -> Any:
    p = await _api(ctx, "POST", "/agent/proposals",
                   body={"action_type": action_type, "title": title, "rationale": rationale, "payload": payload})
    return {"proposal_id": p["id"], "status": p["status"], "preview": p["preview"],
            "next": "Waiting for a person to approve it in the app (the AI Agents page)."}


@mcp.tool(annotations=PROPOSE)
async def propose_fact(ctx: Context, text: str, rationale: str, topic: str | None = None,
                       property_id: str | None = None, agents: list[str] | None = None,
                       fact_id: str | None = None, archive: bool = False) -> Any:
    """Propose a new household fact (a rule or decision every agent should follow), or, with
    fact_id from list_facts, a change to one (archive=true retires it). topic: general, rentals,
    tax, income, categories or insurance (default general). agents: names of the built-in agents it applies to
    (empty = all). Only propose facts the household has actually decided or confirmed; a person
    approves each one."""
    if fact_id:
        payload = {"fact_id": fact_id, "text": text or None, "topic": topic, "agents": agents,
                   "property_id": property_id, "status": "archived" if archive else None}
        title = ("Archive" if archive else "Change") + " a household fact"
        return await _propose(ctx, "fact.update", title, rationale, {k: v for k, v in payload.items() if v is not None})
    payload = {"text": text, "topic": topic or "general", "property_id": property_id, "agents": agents or []}
    return await _propose(ctx, "fact.create", f"New household fact: {text[:150]}", rationale,
                          {k: v for k, v in payload.items() if v is not None})


@mcp.tool(annotations=PROPOSE)
async def propose_categorize_transactions(ctx: Context, transaction_ids: list[str], title: str, rationale: str,
                                          category_label: str | None = None,
                                          category_id: str | None = None) -> Any:
    """Propose setting the category of up to 500 transactions (ids from search_transactions).
    Give category_label, the label reports use, e.g. "Housing > Property Tax" or "Income > Rental
    Income" (the labels already on transactions show the scheme), or a custom category_id from
    list_categories. The transactions are then marked as categorized by hand."""
    if (category_label is None) == (category_id is None):
        raise ToolError("Give exactly one of category_label or category_id")
    payload: dict = {"transaction_ids": transaction_ids}
    payload["category_label" if category_label else "category_id"] = category_label or category_id
    return await _propose(ctx, "transaction.categorize", title, rationale, payload)


@mcp.tool(annotations=PROPOSE)
async def propose_property_expense(ctx: Context, property_id: str, expense_date: date, amount: str,
                                   category: str, description: str, title: str, rationale: str,
                                   vendor: str | None = None, is_capex: bool = False, notes: str | None = None,
                                   transaction_id: str | None = None) -> Any:
    """Propose adding a property expense. category: repair, appliance, landscaping, cleaning, inspection,
    plumbing, electrical, roofing, hvac, management_fee, administrative, leasing_fee, loan_principal, other.
    is_capex=true for improvements/appliances that are depreciated rather than expensed."""
    return await _propose(ctx, "property.expense.add", title, rationale, {
        "property_id": property_id, "expense_date": expense_date.isoformat(), "amount": amount,
        "category": category, "description": description, "vendor": vendor, "is_capex": is_capex,
        "notes": notes, "transaction_id": transaction_id})


@mcp.tool(annotations=PROPOSE)
async def propose_lease_payment(ctx: Context, lease_id: str, payment_date: date, amount: str,
                                title: str, rationale: str, method: str | None = None,
                                notes: str | None = None, transaction_id: str | None = None) -> Any:
    """Propose recording a rent payment (gross rent) against a lease. method: cash, check, ach, zelle, other."""
    return await _propose(ctx, "lease.payment.add", title, rationale, {
        "lease_id": lease_id, "payment_date": payment_date.isoformat(), "amount": amount, "method": method,
        "notes": notes, "transaction_id": transaction_id})


@mcp.tool(annotations=PROPOSE)
async def propose_salary_withholding(ctx: Context, user_id: str, year: int, values: dict[str, str],
                                     title: str, rationale: str, employer_name: str | None = None) -> Any:
    """Propose full-year W-2 figures for a person (user_id from list_household_members). values keys:
    gross_wages, federal_wages, medicare_wages, federal_income_tax, state_income_tax, social_security_tax,
    medicare_tax, traditional_401k, roth_401k, esop_income, hsa, health_insurance, group_term_life,
    fsa_section125. Project year-to-date paystub figures to the full year first."""
    return await _propose(ctx, "salary.withholding.upsert", title, rationale,
                          {"user_id": user_id, "year": year, "values": values, "employer_name": employer_name})


# ─── HTTP app ────────────────────────────────────────────────────────────────

_mcp_app = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    # Bearer keys are required on every request, so DNS-rebinding protection adds
    # nothing; Caddy limits /mcp to the home network.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    host="0.0.0.0",
)


async def app(scope, receive, send):
    """Health check, plus refuse anything without an agent key before the MCP layer sees it."""
    if scope["type"] == "http":
        if scope["path"] == "/health":
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"ok"})
            return
        auth = dict(scope.get("headers") or []).get(b"authorization", b"")
        if not auth.lower().startswith(b"bearer mft_"):
            body = b'{"error":"Send Authorization: Bearer mft_... (create a key in the AI Agents page)"}'
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
            await send({"type": "http.response.body", "body": body})
            return
    await _mcp_app(scope, receive, send)
