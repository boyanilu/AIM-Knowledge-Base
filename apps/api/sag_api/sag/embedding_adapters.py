"""Select the engine's native adapter or retain the configured text provider."""

from aimlab.sag.multimodal.embedding import DashScopeEmbeddingAdapter, is_qwen_vl_embedding

from sag_api.core.embedding_policy import with_embedding_batch_limit

__all__ = ["DashScopeEmbeddingAdapter", "apply_embedding_policy", "is_qwen_vl_embedding"]


def apply_embedding_policy(adapter, config, *, keyless: bool = False):
    if config is not None and is_qwen_vl_embedding(config.model):
        return DashScopeEmbeddingAdapter(config, keyless=keyless)
    return with_embedding_batch_limit(adapter, config)
