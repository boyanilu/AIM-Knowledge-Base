"""Embedding credential origins, adapter selection and provider batch limits."""

from urllib.parse import urlsplit


def is_qwen_vl_embedding(model: str) -> bool:
    name = model.rsplit("/", 1)[-1].casefold().partition(":")[0]
    return name == "qwen3-vl-embedding"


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


def dashscope_base_url(base_url: str) -> str:
    """Keep the configured host and gateway prefix when switching to the native SDK."""
    url = urlsplit(base_url)
    if (
        url.scheme not in {"http", "https"} or not url.hostname
        or url.username is not None or url.password is not None or url.query or url.fragment
    ):
        raise ValueError("DashScope embedding requires an HTTP(S) base URL without credentials, query or fragment")
    path = url.path.rstrip("/")
    suffix = "/services/embeddings/multimodal-embedding/multimodal-embedding"
    if path.endswith(suffix):
        path = path.removesuffix(suffix)
    if path.endswith("/compatible-mode/v1"):
        path = path.removesuffix("/compatible-mode/v1") + "/api/v1"
    return url._replace(path=path).geturl()


def _batch_limit(config):
    if config is None:
        return None
    if is_qwen_vl_embedding(config.model):
        return 20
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

    async def batch_generate_multimodal(self, items):
        if len(items) <= self.limit:
            return await self.original.batch_generate_multimodal(items)
        vectors = []
        for start in range(0, len(items), self.limit):
            vectors.extend(await self.original.batch_generate_multimodal(items[start : start + self.limit]))
        return vectors


def with_embedding_batch_limit(adapter, config):
    """Split requests where the selected embedding resource has a known batch limit."""
    limit = _batch_limit(config)
    return _BatchLimitedEmbeddingAdapter(adapter, limit) if limit is not None else adapter
