from fastapi import APIRouter

from sag_api.api.v1 import (
    activity,
    agents,
    attachments,
    auth,
    chatbot,
    dify,
    documents,
    embedding_reset,
    insights,
    jobs,
    knowledge,
    knowledge_bundle,
    octx,
    openai,
    search,
    source_snapshots,
    sources,
    storage_bootstrap,  # [storage-bootstrap]
    system,
    universe,
)
from sag_api.core.config import settings

api_router = APIRouter(prefix="/api/v1")
for _module in (
    auth,
    dify,
    sources,
    source_snapshots,
    documents,
    embedding_reset,
    insights,
    knowledge,
    jobs,
    search,
    agents,
    openai,
    activity,
    attachments,
    storage_bootstrap,  # [storage-bootstrap]
    system,
    universe,
    octx,
    knowledge_bundle,
):
    api_router.include_router(_module.router)
api_router.include_router(chatbot.router, prefix="/system")
api_router.include_router(search.global_router)

if settings.has_feature("pcd"):
    from sag_api.api.v1 import pcd

    api_router.include_router(pcd.router)

__all__ = ["api_router"]
