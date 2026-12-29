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
    pcd,
    search,
    source_snapshots,
    sources,
    storage_bootstrap,  # [storage-bootstrap]
    system,
    universe,
)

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
    pcd,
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

__all__ = ["api_router"]
