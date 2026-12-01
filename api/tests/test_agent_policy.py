"""What an agent key may and may not do (Phase 0 policy, Hybrid AI documents rule)."""

import pytest

from app.core.agent_auth import access_error, generate_key, hash_key, is_agent_bearer


class _Req:
    def __init__(self, auth: str):
        self.headers = {"authorization": auth}


@pytest.mark.parametrize("method,path,scopes,allowed", [
    ("GET", "/api/v1/accounts", ["read"], True),
    ("GET", "/api/v1/accounts", ["propose"], False),
    ("HEAD", "/api/v1/properties", ["read"], True),
    ("POST", "/api/v1/agent/proposals", ["read", "propose"], True),
    ("POST", "/api/v1/agent/proposals", ["read"], False),
    ("POST", "/api/v1/agent/proposals/x/approve", ["read", "propose"], False),
    ("PATCH", "/api/v1/transactions/x", ["read", "propose"], False),
    ("DELETE", "/api/v1/properties/x", ["read", "propose", "documents"], False),
    ("PUT", "/api/v1/tax-planning/profile", ["read", "propose"], False),
    ("GET", "/api/v1/auth/me", ["read"], False),
    ("GET", "/api/v1/agent/keys", ["read"], False),
    ("GET", "/api/v1/agent/actions", ["read"], False),
    ("GET", "/api/v1/plaid/items", ["read"], False),
    ("GET", "/api/v1/snaptrade/accounts", ["read"], False),
    # Hybrid AI: raw files need the documents scope; the local model's answer only needs read
    ("GET", "/api/v1/financial-documents/x/download", ["read"], False),
    ("GET", "/api/v1/financial-documents/x/download", ["read", "documents"], True),
    ("GET", "/api/v1/financial-documents/x/download", ["documents"], False),
    ("POST", "/api/v1/ai/ask-document", ["read"], True),
    ("POST", "/api/v1/ai/ask-document", ["propose"], False),
    ("POST", "/api/v1/ai/chat", ["read", "documents"], False),
    # Running agents and suggesting fixes is for people
    ("POST", "/api/v1/reconciliation/run", ["read", "propose"], False),
    ("POST", "/api/v1/document-intake/run", ["read", "propose"], False),
    # Household facts: agents read them and propose changes; only people write them
    ("GET", "/api/v1/facts", ["read"], True),
    ("POST", "/api/v1/facts", ["read", "propose"], False),
    ("PUT", "/api/v1/facts/x", ["read", "propose"], False),
    ("DELETE", "/api/v1/facts/x", ["read", "propose"], False),
])
def test_access_policy(method, path, scopes, allowed):
    assert (access_error(method, path, scopes) is None) == allowed


def test_keys_are_random_and_only_the_hash_is_kept():
    k1, prefix, digest = generate_key()
    k2, _, _ = generate_key()
    assert k1 != k2 and k1.startswith("mft_") and prefix == k1[:12]
    assert digest == hash_key(k1) and k1 not in digest and len(digest) == 64


def test_bearer_detection():
    assert is_agent_bearer(_Req("Bearer mft_abc"))
    assert is_agent_bearer(_Req("bearer mft_abc"))
    assert not is_agent_bearer(_Req("Bearer eyJhbGciOi"))   # a person's JWT
    assert not is_agent_bearer(_Req(""))
