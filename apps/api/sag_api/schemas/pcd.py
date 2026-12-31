"""Exact field filters for published production control documents."""

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from sag_api.parsing.pcd import identifier, microns

Key = Annotated[str, AfterValidator(identifier), StringConstraints(min_length=1, max_length=128, pattern=r"^[^\x00]+$")]
Id = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
Revision = Literal["current", "historical", "unknown"]
PcdGrouping = Literal[
    "document", "row", "device", "fastener", "revision", "drawing", "item", "ref", "layer_count",
    "material", "entry", "middle", "exit", "thickness_mm", "entry_mm", "middle_mm", "exit_mm", "total_mm",
]


class PcdFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    identifier: Key | None = Field(None, description="一个完整编号，可为 PCD 主号或全号、牌号、设备、图号或引用号")
    fastener: Key | None = Field(None, description="用户指定的紧固件牌号，提供时必须传入")
    device: Key | None = Field(None, description="用户指定的设备编号，提供时必须传入，保留前导零")
    drawing: Key | None = Field(None, description="产品图号或组件号")
    ref: Key | None = Field(None, description="PCD 控制项引用的编号，不代表已取得标准正文")
    item: Key | None = None
    revision: Key | None = None
    row_no: int | None = Field(None, ge=1, le=999, description="文件首页适用工况的行号")
    revision_mode: Literal["all", "current", "historical", "unknown"] = Field(
        "all", description="查历史 PCD 或历史工况默认 all。historical 仅查档案明确已替代的旧版"
    )
    layer_count: Literal[2, 3] | None = None
    entry: Key | None = Field(None, description="入刀侧材料牌号")
    entry_mm: str | None = None
    middle: Key | None = Field(None, description="中间层材料牌号")
    middle_mm: str | None = None
    exit: Key | None = Field(None, description="出刀侧材料牌号")
    exit_mm: str | None = None
    total_mm: str | None = None
    group_by: PcdGrouping = Field(
        "document", description="默认按文件返回。明确要求工况明细用 row，询问某一参数有哪些取值时填该字段名。"
        "material 和 thickness_mm 跨层去重。用作筛选的参数不改变返回单位。"
    )
    offset: int = Field(0, ge=0, le=10_000_000, description="按 group_by 指定的单位跳过的结果数")
    page_size: int = Field(10, ge=1, le=100)

    @model_validator(mode="after")
    def check_layers(self) -> Self:
        if self.layer_count == 2 and (self.middle is not None or self.middle_mm is not None):
            raise ValueError("双层工况不能指定中间层")
        parts = [microns(v) for v in (self.entry_mm, self.middle_mm, self.exit_mm) if v is not None]
        count = self.layer_count or (3 if self.middle is not None or self.middle_mm is not None else None)
        if self.total_mm is not None:
            total = microns(self.total_mm)
            # With just entry and exit and no explicit layer count a third
            # layer may still account for the remaining thickness.
            complete = count is not None and len(parts) == count
            missing = (count or 2) - len(parts)
            if (complete and sum(parts) != total) or sum(parts) + missing > total:
                raise ValueError("各层厚度与总厚度不一致")
        return self


class PcdSearchRequest(PcdFilters):
    # Omitted = all visible sources. An empty explicit scope must never broaden a search.
    source_ids: list[Id] | None = Field(None, min_length=1, max_length=256)


class PcdIndexRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: Id
    after_id: Id | None = None
    build_id: Id | None = Field(None, description="同一次补建和重试使用相同标识，主动重新补建时换用新标识")


class PcdIndexResponse(BaseModel):
    scanned: int
    indexed: int
    incomplete: int
    next_id: str | None


class PcdLayer(BaseModel):
    side: Literal["entry", "middle", "exit"]
    material: str
    thickness_mm: str


class PcdOrigin(BaseModel):
    index_id: str
    source_id: str
    source_name: str
    document_id: str
    filename: str
    code: str
    revision: str
    revision_state: Revision
    simulated: bool
    method: Literal["text", "ocr"]
    page: int = 1


class PcdFile(PcdOrigin):
    fastener: str
    device: str
    drawings: list[str]
    references: dict[str, str]


class PcdLocation(BaseModel):
    row_no: int
    outside_range: bool
    raw: str
    bbox: tuple[float, float, float, float] | None


class PcdRow(PcdLocation):
    layers: list[PcdLayer]
    total_mm: str


class PcdDocumentHit(PcdFile):
    rows: list[PcdRow] = Field(min_length=1, description="该发布文件内所有满足查询条件的工况，按原行号排列")


class PcdHit(PcdFile, PcdRow):
    """One physical row in the explicit detail view."""


class PcdValueHit(PcdOrigin, PcdLocation):
    """Counts for a distinct value, with one matching source row as an example."""

    value: str
    document_count: int
    row_count: int


class PcdIssue(BaseModel):
    source_name: str
    filename: str
    rejected_rows: list[int]


class PcdSearchResponse(BaseModel):
    indexed_documents: int
    incomplete_documents: int
    issues: list[PcdIssue]
    document_count: int
    row_count: int
    group_by: PcdGrouping
    result_count: int
    hits: list[PcdDocumentHit | PcdHit | PcdValueHit]
    next_offset: int | None
