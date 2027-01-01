from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, Field, Json, model_validator

from sag_api.core.config import settings
from sag_api.enums import CommonSearchStrategy, SearchStrategy
from sag_api.schemas.chunk import CitationDocument
from sag_api.schemas.insight import EntityOut, GraphRelationOut

# The process binds its edition before FastAPI builds request validators and OpenAPI.
if TYPE_CHECKING or settings.has_feature("jev"):
    PublicSearchStrategy = SearchStrategy
else:
    PublicSearchStrategy = CommonSearchStrategy


class _SearchOptions(BaseModel):
    query: str = Field(default="", max_length=4000)
    strategy: PublicSearchStrategy | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    image_top_k: int = Field(default=3, ge=0, le=10)


class ConnectorImageSearchRequest(_SearchOptions, extra="forbid"):
    """Only multipart search fields. The required image is scoped to this request."""

    source_ids: Json[Annotated[list[str], Field(min_length=1, max_length=256)]] | None = None


class SearchRequest(_SearchOptions):
    image_attachment_id: str | None = Field(default=None, max_length=200)
    include_ranked_candidates: bool = False

    @model_validator(mode="after")
    def _require_query_or_image(self) -> SearchRequest:
        if not self.query.strip() and not (self.image_attachment_id and self.image_attachment_id.strip()):
            raise ValueError("query 或 image_attachment_id 至少提供一项")
        return self


class GlobalSearchRequest(SearchRequest):
    """工作空间级搜索：默认有界候选分区，可传 source_ids 收窄（如 @某信源）。"""

    source_ids: list[str] | None = Field(default=None, max_length=256)
    save_exploration: bool = False


class ImageHitOut(BaseModel):
    id: str
    source_id: str
    source_name: str | None = None
    document_id: str
    image_url: str
    caption: str = ""
    heading: str = ""
    score: float = 0.0
    publication_id: str | None = Field(default=None, exclude=True)
    chunk_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    match_kind: str | None = Field(default=None, exclude_if=lambda value: value is None)
    context_status: str | None = Field(default=None, exclude_if=lambda value: value is None)
    reason: str | None = Field(default=None, exclude_if=lambda value: value is None)
    citation: CitationDocument | None = Field(default=None, exclude_if=lambda value: value is None)


class SectionOut(BaseModel):
    chunk_id: str | None
    heading: str
    content: str
    score: float
    rank: int
    source_id: str | None
    source_name: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    citation: CitationDocument | None = Field(default=None, exclude_if=lambda value: value is None)


class SearchEventOut(BaseModel):
    id: str
    document_id: str | None = None
    publication_id: str | None = Field(default=None, exclude=True)
    source_id: str | None = None
    source_name: str | None = None
    title: str
    summary: str = ""
    category: str = ""
    rank: int = 0
    parent_id: str | None = None
    chunk_id: str | None = None
    start_time: datetime | None = None
    score: float = 0.0


class SearchSourceHitOut(BaseModel):
    source_id: str
    source_name: str | None = None
    event_hits: int = 0
    max_score: float = 0.0
    latest_event_time: datetime | None = None


class SearchResponse(BaseModel):
    query: str
    sections: list[SectionOut]
    images: list[ImageHitOut] = Field(default_factory=list)
    events: list[SearchEventOut] = Field(default_factory=list)
    entities: list[EntityOut] = Field(default_factory=list)
    relations: list[GraphRelationOut] = Field(default_factory=list)
    source_hits: list[SearchSourceHitOut] = Field(default_factory=list)
    summary: str = ""
    exploration_id: str | None = None
    stats: dict[str, Any]


class EvalCompareRequest(BaseModel):
    """/search/eval-compare 请求体:同一 query,多策略并排跑。"""

    query: str = Field(min_length=1, max_length=4000)
    strategies: list[PublicSearchStrategy] = Field(min_length=2, max_length=4)
    source_ids: list[str] | None = Field(default=None, max_length=256)
    top_k: int | None = Field(default=None, ge=1, le=50)
    judge: bool = True  # 前端可临时关掉;是否真的调 LLM 还看后台 settings 开关
    include_ranked_candidates: bool = False


class EvalStrategyResultOut(BaseModel):
    strategy: PublicSearchStrategy
    sections: list[SectionOut]
    stats: dict[str, Any]
    error: str | None = None


class EvalJudgeOut(BaseModel):
    a_strategy: PublicSearchStrategy
    b_strategy: PublicSearchStrategy
    winner: str  # "A" | "B" | "tie"
    reason: str


class EvalCompareResponse(BaseModel):
    query: str
    results: list[EvalStrategyResultOut]
    judges: list[EvalJudgeOut] = Field(default_factory=list)
    judge_enabled: bool
    judge_reason: str | None = None  # 例:LLM 未配置 / 后台 flag 关闭
