"""Bearer-key authentication and access policy for AI agents.

An agent sends `Authorization: Bearer mft_…`. The key acts as the user who
created it, restricted to:
  - GET/HEAD requests            needs the "read" scope
  - POST /api/v1/ai/ask-document needs the "read" scope (a local model reads the
                                 document and returns only its answer)
  - GET …/download (raw files)   needs the "documents" scope as well. Give it only
                                 to agents whose model runs on the home network.
  - POST /api/v1/agent/proposals needs the "propose" scope
Everything else is refused: agents change data only through proposals that a
person approves. Keys, the audit log and login routes are off limits.
"""

import hashlib
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import AgentKey
from app.services.agent_control import PAUSED_MESSAGE, agents_paused
from app.models.user import User

logger = logging.getLogger(__name__)

KEY_PREFIX = "mft_"
SCOPES = ("read", "propose", "documents")
PROPOSALS_PATH = "/api/v1/agent/proposals"
ASK_DOCUMENT_PATH = "/api/v1/ai/ask-document"
AGENT_DENIED_PREFIXES = ("/api/v1/auth", "/api/v1/agent/keys", "/api/v1/agent/actions", "/api/v1/plaid", "/api/v1/snaptrade")
_LAST_USED_RESOLUTION = timedelta(minutes=1)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def generate_key() -> tuple[str, str, str]:
    """(full key — shown once, display prefix, sha256 hash to store)."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    return key, key[:12], hash_key(key)


def is_agent_bearer(request: Request) -> bool:
    auth = request.headers.get("authorization", "")
    return auth[:7].lower() == "bearer " and auth[7:].strip().startswith(KEY_PREFIX)


def access_error(method: str, path: str, scopes: list[str]) -> str | None:
    """Why an agent with these scopes may not make this request, or None if it may."""
    if any(path == p or path.startswith(p + "/") for p in AGENT_DENIED_PREFIXES):
        return "Agents can't use this endpoint."
    if method in ("GET", "HEAD"):
        if "read" not in scopes:
            return "This key doesn't have the read scope."
        if path.rstrip("/").endswith("/download") and "documents" not in scopes:
            return ("Raw documents stay on the home network (Hybrid AI). This key doesn't have the "
                    f"documents scope; use POST {ASK_DOCUMENT_PATH} to have the local model answer from it.")
        return None
    if method == "POST" and path.rstrip("/") == ASK_DOCUMENT_PATH:
        return None if "read" in scopes else "This key doesn't have the read scope."
    if method == "POST" and path.rstrip("/") == PROPOSALS_PATH:
        return None if "propose" in scopes else "This key doesn't have the propose scope."
    return ("Agents can't change data directly. Create a proposal "
            f"(POST {PROPOSALS_PATH}) for a person to approve.")


async def authenticate_agent(request: Request, db: AsyncSession) -> User:
    key = request.headers["authorization"][7:].strip()
    now = datetime.now(timezone.utc)
    agent = (await db.execute(select(AgentKey).where(AgentKey.key_hash == hash_key(key)))).scalar_one_or_none()
    if agent is None or agent.revoked_at is not None or (agent.expires_at and agent.expires_at <= now):
        client = request.client.host if request.client else "?"
        logger.warning("Rejected agent key %s… from %s for %s %s", key[:8], client, request.method, request.url.path)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid, revoked or expired agent key")

    # Read by the audit middleware once the response is ready (refused requests are logged too)
    request.state.agent_key_id = agent.id
    request.state.agent_household_id = agent.household_id
    request.state.agent_user_id = agent.user_id

    # Kill switch: every key is refused while the household has paused its agents
    if await agents_paused(db, agent.household_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=PAUSED_MESSAGE)

    # scope["path"] is the decoded path the router matches, so encoded variants can't slip past
    error = access_error(request.method, request.scope.get("path") or request.url.path, list(agent.scopes or []))
    if error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=error)

    user = (await db.execute(select(User).where(User.id == agent.user_id))).scalar_one_or_none()
    if user is None or not user.is_active or user.household_id != agent.household_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Agent key's user is inactive")

    if agent.last_used_at is None or now - agent.last_used_at >= _LAST_USED_RESOLUTION:
        await db.execute(update(AgentKey).where(AgentKey.id == agent.id).values(last_used_at=now))
        await db.commit()
    return user


def agent_key_id(request: Request) -> uuid.UUID | None:
    return getattr(request.state, "agent_key_id", None)
