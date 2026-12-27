"""SAG clients for query-only chatbot model overrides."""

from __future__ import annotations

import math

from sag_api.core import chatbot_runtime
from sag_api.core.chatbot_config import KEYLESS_API_KEY, error
from sag_api.core.chatbot_runtime import operation, query_scope, safe_failure
from sag_api.core.errors import ConfigurationError


class KeylessEmbeddingAdapter:
    """Native query adapter using SDK request options; no SDK methods are replaced."""

    def __init__(self, config):
        self.config = config
        self.client = None

    async def _generate(self, input_data, expected_count):
        from openai import AsyncOpenAI, omit

        if self.client is None:
            self.client = AsyncOpenAI(
                api_key=KEYLESS_API_KEY,
                base_url=self.config.base_url,
                timeout=self.config.timeout,
                max_retries=self.config.max_retries,
            )
        request = {"input": input_data, "model": self.config.model}
        if self.config.request_dimensions is not None:
            request["dimensions"] = self.config.request_dimensions
        response = await self.client.embeddings.create(
            **request,
            extra_headers={"Authorization": omit},
        )
        if len(response.data) != expected_count or sorted(item.index for item in response.data) != list(
            range(expected_count)
        ):
            raise error("Query embedding returned an invalid result count or indices")
        return [item.embedding for item in sorted(response.data, key=lambda item: item.index)]

    async def generate(self, text):
        from aimlab.sag.core.ai.embedding import truncate_for_embedding

        return (await self._generate(truncate_for_embedding(text, self.config.max_tokens), 1))[0]

    async def batch_generate(self, texts):
        from aimlab.sag.core.ai.embedding import truncate_for_embedding

        if not texts:
            return []
        return await self._generate(
            [truncate_for_embedding(text, self.config.max_tokens) for text in texts],
            len(texts),
        )

    async def close(self):
        if self.client is not None:
            await self.client.close()
            self.client = None


def build_query_adapter(snapshot: chatbot_runtime.Snapshot, kind: str):
    from aimlab.sag.config import EmbeddingConfig, LLMConfig
    from aimlab.sag.core.adapters.defaults import (
        OpenAIEmbeddingAdapter,
        OpenAILLMAdapter,
    )

    from sag_api.sag.config_builder import _structured_output_mode
    from sag_api.sag.embedding_adapters import apply_embedding_policy

    if kind == "llm":
        settings = snapshot.settings
        config = LLMConfig(
            provider="litellm",
            model=settings.routed_llm_model,
            api_key=settings.llm_api_key or KEYLESS_API_KEY,
            base_url=settings.llm_base_url,
            temperature=settings.effective_llm_temperature,
            max_tokens=settings.llm_max_tokens,
            timeout=max(1, (settings.llm_timeout_ms + 999) // 1000),
            max_retries=settings.llm_max_retries,
            structured_output_mode=_structured_output_mode(settings),
        )
        return OpenAILLMAdapter(config=config)
    else:
        connection = snapshot.connections["embedding"]
        config = EmbeddingConfig(
            model=snapshot.stock.embedding_model,
            api_key=connection.api_key or KEYLESS_API_KEY,
            base_url=connection.base_url,
            schema_dimensions=snapshot.stock.effective_embedding_schema_dimensions,
            request_dimensions=snapshot.stock.effective_embedding_request_dimensions,
            max_tokens=snapshot.stock.embedding_max_tokens,
            timeout=snapshot.stock.embedding_timeout,
        )
        if connection.api_key:
            adapter = OpenAIEmbeddingAdapter(config=config)
        else:
            adapter = KeylessEmbeddingAdapter(config)
        return apply_embedding_policy(adapter, config, keyless=not connection.api_key)


class ScopedAdapter:
    """Registry wrapper: durable calls delegate to the original, query calls to their snapshot."""

    def __init__(self, original, kind):
        self.original, self.kind = original, kind

    def __getattr__(self, name):
        return getattr(self.original, name)

    async def invoke(self, name, *args, **kwargs):
        active = operation.get()
        if not query_scope.get() or active is None or not active.connections[self.kind].enabled:
            return await getattr(self.original, name)(*args, **kwargs)
        if (
            self.kind == "embedding"
            and active.stock.active_vector_generation != chatbot_runtime.manager.stock.active_vector_generation
        ):
            # A long-lived chat can search again after an index switch. Use the
            # embedding adapter attached to the index opened for this search.
            return await getattr(self.original, name)(*args, **kwargs)
        try:
            result = await getattr(active.adapter(self.kind), name)(*args, **kwargs)
            if self.kind == "embedding":
                vectors = [result] if name == "generate" else result
                expected = active.stock.effective_embedding_schema_dimensions
                count = 1 if name == "generate" else len(args[0])
                if len(vectors) != count or any(
                    len(vector) != expected
                    or any(
                        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in vector
                    )
                    for vector in vectors
                ):
                    raise error("Query embedding returned malformed vectors or mismatched dimensions")
            return result
        except ConfigurationError:
            raise
        except Exception as exc:  # noqa: BLE001 -- hide provider response bodies at the query boundary.
            raise safe_failure(self.kind, exc) from None

    async def chat(self, *args, **kwargs):
        return await self.invoke("chat", *args, **kwargs)

    async def chat_with_schema(self, *args, **kwargs):
        return await self.invoke("chat_with_schema", *args, **kwargs)

    async def chat_with_schema_once(self, *args, **kwargs):
        return await self.invoke("chat_with_schema_once", *args, **kwargs)

    async def generate(self, *args, **kwargs):
        return await self.invoke("generate", *args, **kwargs)

    async def batch_generate(self, *args, **kwargs):
        return await self.invoke("batch_generate", *args, **kwargs)

    async def close(self):
        await self.original.close()


_adapters_installed = False


def install_query_adapters():
    """Register SAG's contextual AI adapters using the engine's provider API."""
    global _adapters_installed
    if _adapters_installed:
        return
    from aimlab.sag.core.adapters import defaults, registry

    from sag_api.sag.embedding_adapters import apply_embedding_policy

    registry.register("llm", "openai", lambda **kwargs: ScopedAdapter(defaults.OpenAILLMAdapter(**kwargs), "llm"))
    registry.register(
        "embedding",
        "openai",
        lambda **kwargs: ScopedAdapter(
            apply_embedding_policy(defaults.OpenAIEmbeddingAdapter(**kwargs), kwargs.get("config")), "embedding"
        ),
    )
    _adapters_installed = True
