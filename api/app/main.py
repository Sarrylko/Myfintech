import logging
import time

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.core.config import settings
from app.core.database import async_session
from app.models.agent import AgentAction
from app.services.agent_control import AgentsPaused, DailyCapReached
from app.routers import agent, ai, categorizer, data_health, document_intake, facts, property_watch, reconciliation, tax_watch, weekly_brief, analytics, auth, accounts, budget, business_documents, business_entities, capital_events, categories, email_watches, financial_documents, goals, health, insurance, investment_transactions, investments, networth, plaid, properties, property_cost_statuses, property_details, property_documents, receipts, recurring, rentals, reports, retirement, rules, salary, snaptrade, tax_planning, users, vehicles

logging.basicConfig(
    level=getattr(logging, settings.api_log_level.upper()),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)

# ─── Security headers middleware ───────────────────────────────────────────────
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        if settings.environment != "development":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response


# ─── Agent audit log ───────────────────────────────────────────────────────────
# Every request made with an agent key (allowed or refused) gets a row in
# agent_actions. app.core.agent_auth sets request.state.agent_* once the key
# is recognised.
class AgentAuditMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        started = time.monotonic()
        response = await call_next(request)
        key_id = getattr(request.state, "agent_key_id", None)
        if key_id is not None:
            try:
                async with async_session() as db:
                    db.add(AgentAction(
                        household_id=request.state.agent_household_id,
                        agent_key_id=key_id,
                        user_id=request.state.agent_user_id,
                        kind="request",
                        method=request.method,
                        path=request.url.path[:500],
                        query=(request.url.query or None) and request.url.query[:2000],
                        status_code=response.status_code,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    ))
                    await db.commit()
            except Exception:
                logging.getLogger(__name__).exception("Couldn't write agent audit row")
        return response


# Rate limiter — backed by Redis so limits survive across worker restarts
limiter = Limiter(key_func=get_remote_address, storage_uri=settings.redis_url)

app = FastAPI(
    title="MyFintech API",
    version="0.6.0",
    docs_url="/docs" if settings.environment == "development" else None,
    redoc_url=None,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(AgentAuditMiddleware)

# ─── CORS ──────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=(
        ["http://localhost:3000", f"http://{settings.domain}"]
        if settings.environment == "development"
        else [f"https://{settings.domain}"]
    ),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "Accept", "Origin", "X-Requested-With"],
)

# ─── Routers ──────────────────────────────────
app.include_router(health.router)
app.include_router(auth.router, prefix="/api/v1")
app.include_router(accounts.router, prefix="/api/v1")
app.include_router(categories.router, prefix="/api/v1")
app.include_router(plaid.router, prefix="/api/v1")
app.include_router(rules.router, prefix="/api/v1")
app.include_router(properties.router, prefix="/api/v1")
app.include_router(property_details.router, prefix="/api/v1")
app.include_router(property_documents.router, prefix="/api/v1")
app.include_router(property_cost_statuses.router, prefix="/api/v1")
app.include_router(financial_documents.router, prefix="/api/v1")
app.include_router(capital_events.router, prefix="/api/v1")
app.include_router(investments.router, prefix="/api/v1")
app.include_router(investment_transactions.router, prefix="/api/v1")
app.include_router(recurring.router, prefix="/api/v1")
app.include_router(rentals.router, prefix="/api/v1")
app.include_router(reports.router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")
app.include_router(budget.router, prefix="/api/v1")
app.include_router(goals.router, prefix="/api/v1")
app.include_router(snaptrade.router, prefix="/api/v1")
app.include_router(networth.router, prefix="/api/v1")
app.include_router(business_entities.router, prefix="/api/v1")
app.include_router(email_watches.router, prefix="/api/v1")
app.include_router(business_documents.router, prefix="/api/v1")
app.include_router(vehicles.router, prefix="/api/v1")
app.include_router(insurance.router, prefix="/api/v1")
app.include_router(retirement.router, prefix="/api/v1")
app.include_router(receipts.router, prefix="/api/v1")
app.include_router(salary.router, prefix="/api/v1")
app.include_router(tax_planning.router, prefix="/api/v1")
app.include_router(ai.router, prefix="/api/v1/ai")
app.include_router(analytics.router, prefix="/api/v1")
app.include_router(agent.router, prefix="/api/v1")


# Paused agents and daily caps become clear errors from any agent's Run button
@app.exception_handler(AgentsPaused)
async def _agents_paused(request, exc):  # noqa: ANN001
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(DailyCapReached)
async def _daily_cap(request, exc):  # noqa: ANN001
    return JSONResponse(status_code=429, content={"detail": str(exc)})

app.include_router(document_intake.router, prefix="/api/v1")
app.include_router(reconciliation.router, prefix="/api/v1")
app.include_router(categorizer.router, prefix="/api/v1")
app.include_router(tax_watch.router, prefix="/api/v1")
app.include_router(property_watch.router, prefix="/api/v1")
app.include_router(data_health.router, prefix="/api/v1")
app.include_router(weekly_brief.router, prefix="/api/v1")
app.include_router(facts.router, prefix="/api/v1")

# Trust X-Forwarded-For from the Caddy reverse proxy so slowapi's
# get_remote_address (and request.client.host generally) sees the real
# client IP instead of Caddy's container IP for every request — otherwise
# all traffic behind the proxy shares a single rate-limit bucket.
app = ProxyHeadersMiddleware(app, trusted_hosts="*")
