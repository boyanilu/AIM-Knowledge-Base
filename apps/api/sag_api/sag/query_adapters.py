"""SAG clients for query-only chatbot model overrides."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from aimlab.sag.core.adapters import AdapterRegistry, truncate_for_embedding
from aimlab.sag.storage import valid_cosine_vector

from sag_api.core import chatbot_runtime
from sag_api.core.chatbot_config import KEYLESS_API_KEY, error
from sag_api.core.chatbot_runtime import operation, query_scope, safe_failure
from sag_api.core.errors import ConfigurationError
from sag_api.sag.config_builder import build_llm_config

# Keep the unwrapped built-ins separate from the query overrides.
_original = AdapterRegistry()


@dataclass
class _SharedQuery:
    text: str
    snapshot: chatbot_runtime.Snapshot
    pending: dict[tuple[ScopedAdapter, bool], asyncio.Future[tuple[float, ...] | None]] = field(default_factory=dict)


_shared_query: ContextVar[_SharedQuery | None] = ContextVar("shared_query_embedding", default=None)


@contextmanager
def share_query_embedding(query: str, *, enabled: bool):
    """Share a successful embedding only between sibling searches in this call."""
    # The request captures its snapshot before the text and event readers
    # enter query scope. Only generate() in that same query scope may reuse it.
    snapshot = operation.get()
    parent = _shared_query.get()
    if enabled and parent is not None and parent.snapshot is snapshot and parent.text == query:
        yield
        return
    group = _SharedQuery(query, snapshot) if enabled and snapshot is not None else None
    token = _shared_query.set(group)
    try:
        yield
    finally:
        _shared_query.reset(token)
        if group is not None:
            group.pending.clear()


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
        return (await self._generate(truncate_for_embedding(text, self.config.max_tokens), 1))[0]

    async def batch_generate(self, texts):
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
    from aimlab.sag.config import EmbeddingConfig

    from sag_api.sag.embedding_adapters import apply_embedding_policy

    if kind == "llm":
        config = build_llm_config(snapshot.settings, fallback_key=KEYLESS_API_KEY)
        return _original.create_llm("openai", config=config)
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
            adapter = _original.create_embedding("openai", config=config)
        else:
            adapter = KeylessEmbeddingAdapter(config)
        return apply_embedding_policy(adapter, config, keyless=not connection.api_key)


def _query_snapshot() -> chatbot_runtime.Snapshot | None:
    return operation.get() if query_scope.get() else None


def active_query_embedding_snapshot() -> chatbot_runtime.Snapshot | None:
    """Select a separate text or image connection only for the matching index."""
    active = _query_snapshot()
    if active is None or not active.connections["embedding"].enabled:
        return None
    # A long-lived chat can search again after an index switch. Use the
    # embedding adapter attached to the index opened for this search.
    if active.stock.active_vector_generation != chatbot_runtime.manager.stock.active_vector_generation:
        return None
    return active


class ScopedAdapter:
    """Registry wrapper: durable calls delegate to the original, query calls to their snapshot."""

    def __init__(self, original, kind, *, llm_config=None, dimensions=None):
        self.original, self.kind = original, kind
        self._llm_config = llm_config
        self._dimensions = dimensions

    def __getattr__(self, name):
        return getattr(self.original, name)

    async def invoke(self, name, *args, **kwargs):
        active = active_query_embedding_snapshot() if self.kind == "embedding" else _query_snapshot()
        if active is None:
            return await getattr(self.original, name)(*args, **kwargs)
        if not active.connections[self.kind].enabled:
            # Responses resolves its endpoint from the operation snapshot. A later
            # tool call can open an engine with a different model and credentials.
            if (
                self._llm_config is not None
                and (active.stock.llm_provider == "responses" or self._llm_config.model.startswith("sag_responses/"))
                and self._llm_config != build_llm_config(active.stock)
            ):
                if not active.stock.llm_configured:
                    raise ConfigurationError("尚未配置 LLM")
                return await getattr(active.adapter("llm"), name)(*args, **kwargs)
            return await getattr(self.original, name)(*args, **kwargs)
        try:
            result = await getattr(active.adapter(self.kind), name)(*args, **kwargs)
            if self.kind == "embedding":
                vectors = [result] if name == "generate" else result
                expected = active.stock.effective_embedding_schema_dimensions
                count = 1 if name == "generate" else len(args[0])
                if len(vectors) != count or any(not valid_cosine_vector(vector, expected) for vector in vectors):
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
        group = _shared_query.get()
        if (
            group is None or self.kind != "embedding" or kwargs
            or args != (group.text,) or _query_snapshot() is not group.snapshot
        ):
            return await self.invoke("generate", *args, **kwargs)

        # An index switch can invalidate a query override during a long operation.
        # Never share across adapters, model snapshots, or the two routes.
        key = (self, active_query_embedding_snapshot() is not None)
        pending = group.pending
        if key in pending:
            vector = await asyncio.shield(pending[key])
            if vector is not None:
                return list(vector)
            return await self.invoke("generate", *args, **kwargs)

        ready = pending[key] = asyncio.get_running_loop().create_future()
        try:
            result = await self.invoke("generate", *args, **kwargs)
            if valid_cosine_vector(result, self._dimensions):
                ready.set_result(tuple(result))
            return result
        finally:
            if not ready.done():
                # Failed or cancelled producers leave siblings free to try independently.
                pending.pop(key, None)
                ready.set_result(None)

    async def batch_generate(self, texts):
        return await self.invoke("batch_generate", texts)

    async def close(self):
        await self.original.close()


def install_query_adapters(registry: AdapterRegistry) -> None:
    """Apply query routing to this caller's adapters without modifying SDK defaults."""
    from sag_api.sag.embedding_adapters import apply_embedding_policy

    registry.register(
        "llm",
        "openai",
        lambda **kwargs: ScopedAdapter(
            _original.create_llm("openai", **kwargs), "llm", llm_config=kwargs.get("config")
        ),
    )
    registry.register(
        "embedding",
        "openai",
        lambda **kwargs: ScopedAdapter(
            apply_embedding_policy(_original.create_embedding("openai", **kwargs), kwargs.get("config")),
            "embedding",
            dimensions=getattr(kwargs.get("config"), "schema_dimensions", None),
        ),
    )
