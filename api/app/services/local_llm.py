"""Client for the household's local model (Ollama on the GPU PC).

Hybrid AI: raw documents (paystubs, statements, leases, receipts) are read only by
this local model. Cloud models see what the MCP tools return — totals, records and
the local model's short answers — never the files themselves.
"""

import logging
from typing import Any

import httpx

from app.core.config import settings

log = logging.getLogger(__name__)


class LocalLLMUnavailable(RuntimeError):
    """The local model isn't configured or isn't answering (the PC may be off)."""


def local_llm_url() -> str:
    url = (settings.local_llm_url or settings.ollama_receipt_url).rstrip("/")
    if not url:
        raise LocalLLMUnavailable("LOCAL_LLM_URL is not set; the local model isn't configured.")
    return url


def _payload(messages: list[dict], model: str | None, num_ctx: int, temperature: float,
             json_format: bool, think: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model or settings.local_llm_model,
        "messages": messages,
        "stream": False,
        # Qwen3 "thinking" roughly triples the time; worth it only for judgement calls
        "think": think,
        "keep_alive": "30m",
        "options": {"temperature": temperature, "num_ctx": num_ctx},
    }
    if json_format:
        payload["format"] = "json"
    return payload


def _content(resp: httpx.Response) -> str:
    resp.raise_for_status()
    return resp.json().get("message", {}).get("content", "")


def chat_sync(messages: list[dict], *, model: str | None = None, num_ctx: int = 8192,
              temperature: float = 0.1, json_format: bool = False, timeout: float = 300) -> str:
    try:
        with httpx.Client(timeout=timeout) as client:
            return _content(client.post(f"{local_llm_url()}/api/chat",
                                        json=_payload(messages, model, num_ctx, temperature, json_format)))
    except httpx.ConnectError as e:
        raise LocalLLMUnavailable(f"The local model at {local_llm_url()} isn't answering (is the PC on?)") from e


async def chat(messages: list[dict], *, model: str | None = None, num_ctx: int = 8192,
               temperature: float = 0.1, json_format: bool = False, timeout: float = 300,
               think: bool = False) -> str:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return _content(await client.post(f"{local_llm_url()}/api/chat",
                                              json=_payload(messages, model, num_ctx, temperature, json_format,
                                                            think)))
    except httpx.ConnectError as e:
        raise LocalLLMUnavailable(f"The local model at {local_llm_url()} isn't answering (is the PC on?)") from e


def installed_models_sync(timeout: float = 10) -> list[str]:
    with httpx.Client(timeout=timeout) as client:
        resp = client.get(f"{local_llm_url()}/api/tags")
        resp.raise_for_status()
        return [m["name"] for m in resp.json().get("models", [])]


async def status() -> dict[str, Any]:
    """Whether the local model and the RAG service answer. Never raises."""
    out: dict[str, Any] = {
        "local_model": settings.local_llm_model,
        "local_vision_model": settings.local_vision_model,
        "cloud_ai_enabled": settings.cloud_ai_enabled,
    }
    try:
        url = local_llm_url()
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{url}/api/tags")
            resp.raise_for_status()
            names = [m["name"] for m in resp.json().get("models", [])]
        out["local_llm"] = {
            "online": True,
            "model_installed": settings.local_llm_model in names,
            "vision_model_installed": settings.local_vision_model in names,
        }
    except Exception as e:  # noqa: BLE001 — a status probe reports, it doesn't fail
        out["local_llm"] = {"online": False, "error": str(e)[:200]}
    if settings.rag_api_url:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(f"{settings.rag_api_url}/health")
            out["rag"] = {"online": resp.status_code == 200}
        except Exception as e:  # noqa: BLE001
            out["rag"] = {"online": False, "error": str(e)[:200]}
    else:
        out["rag"] = {"online": False, "error": "RAG_API_URL is not set"}
    return out
