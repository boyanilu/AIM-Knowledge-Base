"""Probe the original embedding adapter and translate engine failures safely."""

from __future__ import annotations

from typing import NotRequired, TypedDict

from aimlab.sag.config import EmbeddingConfig
from aimlab.sag.core.adapters import AdapterRegistry
from aimlab.sag.exceptions import AIAuthError, AIError, AIInvalidRequestError, AITransientError
from aimlab.sag.storage import valid_cosine_vector

from sag_api.core.config import Settings
from sag_api.sag.embedding_adapters import apply_embedding_policy


class EmbeddingConnectionTestResult(TypedDict):
    ok: bool
    message: str
    code: NotRequired[str]
    dimensions: NotRequired[int]


async def probe_embedding_connection(configuration: Settings) -> EmbeddingConnectionTestResult:
    """Use the original connection, independently of optional query adapters."""
    if not configuration.effective_embedding_api_key:
        return {"ok": False, "message": "No embedding API key configured"}
    try:
        # Use the original adapter directly; query connections cannot replace this test.
        config = EmbeddingConfig(
            model=configuration.embedding_model,
            api_key=configuration.effective_embedding_api_key,
            base_url=configuration.effective_embedding_base_url,
            schema_dimensions=configuration.effective_embedding_schema_dimensions,
            request_dimensions=configuration.effective_embedding_request_dimensions,
            max_tokens=configuration.embedding_max_tokens,
            timeout=configuration.embedding_timeout,
        )
        original = AdapterRegistry().create_embedding("openai", config=config)
        adapter = apply_embedding_policy(original, config)
        try:
            vector = await adapter.generate("SAG embedding connection test")
            if not valid_cosine_vector(vector, config.schema_dimensions):
                raise ValueError("Invalid cosine embedding vector")
        finally:
            await adapter.close()
    except AIAuthError:
        return {
            "ok": False,
            "code": "EMBEDDING_AUTH_FAILED",
            "message": "Embedding authentication failed; check the saved embedding key or enter a key for this card",
        }
    except AIInvalidRequestError:
        return {
            "ok": False,
            "code": "EMBEDDING_REQUEST_REJECTED",
            "message": "Embedding request rejected; check the endpoint, model and supported request dimensions",
        }
    except AITransientError as exc:
        timeout = exc.details.get("failure_kind") == "timeout"
        return {
            "ok": False,
            "code": "EMBEDDING_TIMEOUT" if timeout else "EMBEDDING_UNAVAILABLE",
            "message": "Embedding request timed out; check the endpoint and server availability"
            if timeout else "Embedding service unavailable; check the endpoint, rate limits and server availability",
        }
    except (AIError, ValueError):
        return {
            "ok": False,
            "code": "EMBEDDING_INVALID_RESPONSE",
            "message": (
                "Embedding returned an invalid response; check the returned vector format and configured dimensions"
            ),
        }
    except Exception:  # noqa: BLE001 -- provider bodies and credentials must stay private.
        return {
            "ok": False,
            "message": "Embedding test failed; check endpoint, model, credentials, dimensions and server availability",
        }
    return {
        "ok": True,
        "message": f"Embedding connection successful · {len(vector)} dimensions",
        "dimensions": len(vector),
    }
