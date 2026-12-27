"""Embedding credential origins and text provider batch limits."""

from urllib.parse import urlsplit


def embedding_origin(url: str) -> tuple[str, str, int]:
    """Return a validated HTTP origin without treating the API path as part of it."""
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0
        or parsed.username is not None or parsed.password is not None
        or any(char.isspace() or char in "\\?#" for char in url)
    ):
        raise ValueError("Invalid embedding credential origin")
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def same_embedding_origin(first: str | None, second: str | None) -> bool:
    """Only reuse credentials when both configured destinations can be verified."""
    if not first or not second:
        return False
    try:
        return embedding_origin(first) == embedding_origin(second)
    except ValueError:
        return False


def _batch_limit(config):
    if config is None:
        return None
    host = urlsplit(config.base_url or "").hostname or ""
    if host == "open.bigmodel.cn" and config.model == "embedding-3":
        return 64
    if host == "dashscope.aliyuncs.com" or host.endswith(".cn-beijing.maas.aliyuncs.com"):
        return {"qwen3.7-text-embedding": 20, "text-embedding-v4": 10}.get(config.model)
    return None


class _BatchLimitedEmbeddingAdapter:
    def __init__(self, original, limit):
        self.original = original
        self.limit = limit

    def __getattr__(self, name):
        return getattr(self.original, name)

    async def batch_generate(self, texts):
        if len(texts) <= self.limit:
            return await self.original.batch_generate(texts)
        vectors = []
        for start in range(0, len(texts), self.limit):
            vectors.extend(await self.original.batch_generate(texts[start : start + self.limit]))
        return vectors


def with_embedding_batch_limit(adapter, config):
    """Split requests where the selected embedding resource has a known batch limit."""
    limit = _batch_limit(config)
    return _BatchLimitedEmbeddingAdapter(adapter, limit) if limit is not None else adapter
