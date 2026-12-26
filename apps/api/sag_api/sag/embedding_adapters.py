"""Select embedding adapters for the configured model."""

from __future__ import annotations

import math

from aimlab.sag.config import EmbeddingConfig
from aimlab.sag.core.adapters.models import ModelReuseIdentity, PreparedEmbeddingInput
from aimlab.sag.core.ai.embedding import truncate_for_embedding
from aimlab.sag.core.ai.request_errors import translate_ai_provider_error
from aimlab.sag.exceptions import AIError, AIInvalidRequestError, AITransientError

from sag_api.core.embedding_policy import dashscope_base_url, is_qwen_vl_embedding, with_embedding_batch_limit
from sag_api.core.logging import get_logger

log = get_logger("embedding")


class DashScopeEmbeddingAdapter:
    provider = "dashscope"

    def __init__(self, config: EmbeddingConfig, *, keyless: bool):
        self.config = config
        try:
            self.base_url = dashscope_base_url(config.base_url or "")
        except ValueError:
            raise AIInvalidRequestError("Configure a valid DashScope embedding base URL") from None
        self.keyless = keyless
        self.client = None

    def reuse_identity(self) -> ModelReuseIdentity:
        return ModelReuseIdentity(
            provider=self.provider,
            endpoint=self.base_url,
            model=self.config.model,
            output_options_json=self.config.model_dump_json(
                include={"schema_dimensions", "request_dimensions", "max_tokens"},
            ),
            formatter_version="dashscope.multimodal.text.v1",
        )

    def prepare_input(self, text: str) -> PreparedEmbeddingInput:
        return PreparedEmbeddingInput(truncate_for_embedding(text, self.config.max_tokens), self.reuse_identity())

    async def generate(self, text: str) -> list[float]:
        return (await self.batch_generate([text]))[0]

    async def generate_multimodal(self, item: dict[str, str]) -> list[float]:
        return (await self.batch_generate_multimodal([item]))[0]

    async def batch_generate(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        inputs = [{"text": truncate_for_embedding(text, self.config.max_tokens)} for text in texts]
        return await self.batch_generate_multimodal(inputs)

    async def batch_generate_multimodal(self, items: list[dict[str, str]]) -> list[list[float]]:
        if not items:
            return []
        from dashscope import AsyncClient
        from dashscope.errors import APIConnectionError, APITimeoutError, DashScopeError

        if self.client is None:
            self.client = AsyncClient(
                api_key="" if self.keyless else (self.config.api_key or ""), workspace="",
                base_url=self.base_url, protocol="native", timeout=self.config.timeout,
                max_retries=self.config.max_retries, strict_validation=True,
            )
        normalized: list[dict[str, str]] = []
        for item in items:
            entry = dict(item)
            if "text" in entry and isinstance(entry["text"], str):
                entry["text"] = truncate_for_embedding(entry["text"], self.config.max_tokens)
            normalized.append(entry)
        options = {"model": self.config.model, "dimension": self.config.request_dimensions}
        try:
            result = await self.client.multimodal.embeddings.create(
                input=normalized, **options,
            )
        except APITimeoutError:
            raise AITransientError("DashScope embedding timed out", details={"failure_kind": "timeout"}) from None
        except APIConnectionError:
            raise AITransientError("DashScope embedding unavailable", details={"failure_kind": "transient"}) from None
        except DashScopeError as exc:
            status_code = exc.status_code
            if status_code == 200:
                # Business errors carry HTTP 200; concrete SDK classes retain the semantic status.
                status_code = getattr(type(exc), "status_code", status_code)
            raise translate_ai_provider_error(
                exc, label="DashScope embedding failed", provider=self.provider,
                logger=log, status_code=status_code,
            ) from None

        rows = sorted(result.embeddings, key=lambda row: row.index)
        if [row.index for row in rows] != list(range(len(items))):
            raise AIError(
                "DashScope returned an invalid result count or indices",
                details={"failure_kind": "invalid_embedding_response"},
            )
        dimensions = self.config.schema_dimensions
        for row in rows:
            if not row.embedding or (dimensions is not None and len(row.embedding) != dimensions):
                raise AIError(
                    "DashScope returned an invalid vector dimension",
                    details={"failure_kind": "invalid_embedding_dimensions"},
                )
            if not all(map(math.isfinite, row.embedding)):
                raise AIError(
                    "DashScope returned a non-finite embedding",
                    details={"failure_kind": "invalid_embedding_response"},
                )
        return [row.embedding for row in rows]

    async def close(self) -> None:
        if self.client is not None:
            await self.client.aclose()
            self.client = None


def apply_embedding_policy(adapter, config, *, keyless: bool = False):
    if config is not None and is_qwen_vl_embedding(config.model):
        adapter = DashScopeEmbeddingAdapter(config, keyless=keyless)
    return with_embedding_batch_limit(adapter, config)
