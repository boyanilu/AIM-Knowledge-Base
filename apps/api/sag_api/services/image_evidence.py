"""Bind ranked image hits to evidence in the same published document."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from sag_api.core.db import SessionLocal
from sag_api.core.logging import get_logger
from sag_api.db.models import Document, Source
from sag_api.generation.prompt import build_citations
from sag_api.parsing.formulas import display_formulas, formula_excerpt
from sag_api.parsing.image_captions import FigureCaption, image_captions_by_path
from sag_api.parsing.mineru_artifacts import iter_asset_image_references, legacy_asset_name
from sag_api.sag import EngineManager, RetrievedSection
from sag_api.sag.image_vectors import ImageSearchHit
from sag_api.services.document_image_artifacts import resolve_document_image_artifacts

if TYPE_CHECKING:
    from sag_api.services.image_retrieval import ImageRank

log = get_logger("image_evidence")


@dataclass
class ImageEvidence:
    hit: ImageSearchHit
    source_name: str
    filename: str
    status: str = "unmatched"
    caption: FigureCaption = FigureCaption()
    section: RetrievedSection | None = None
    caption_source: str | None = None
    match_kind: str = "similar"
    routes: tuple[ImageRank, ...] = ()
    input_index: int | None = None
    reason: str | None = None
    expected_assets_dir: str | None = None

    @property
    def assets_dir(self) -> str:
        return self.expected_assets_dir or self.hit.assets_dir

    def _observe(
        self, captions: list[FigureCaption], origin: str, section: RetrievedSection | None = None,
    ) -> None:
        """Count locations by block. Conflicting legends only invalidate the disputed fields."""
        if not captions or self.status == "ambiguous":
            return
        if section and self.section and _key(self.section) != _key(section):
            self.section = None
            self.status, self.reason = "ambiguous", "multiple_chunks"
            self.caption, self.caption_source = FigureCaption(), None
            return
        if section:
            # Prefer a freshly ranked version of a cached passage without changing its text score.
            if not self.section or self.section.metadata.get("score_source") == "image_reference":
                self.section = section
            self.status = "chunk"
        elif self.status == "unmatched":
            self.status = "artifact"
        for candidate in captions:
            old = self.caption
            self.caption = old.merge(candidate)
            if not (self.caption.title or self.caption.panel):
                self.caption_source = None
            elif (self.caption.title and not old.title) or (self.caption.panel and not old.panel):
                self.caption_source = origin
        if self.caption.conflicts and not self.reason:
            self.reason = "caption_conflict"

    @property
    def needs_artifact(self) -> bool:
        if self.status == "ambiguous":
            return False
        caption = self.caption
        return (
            not self.section or (not caption.title and "title" not in caption.conflicts)
            or (bool(caption.marker) and not caption.panel and "panel" not in caption.conflicts)
        )


@dataclass(frozen=True)
class ImageLocation:
    """Immutable publication reference. Rebuild the actual excerpt and citation on every use."""

    hit: ImageSearchHit
    caption: FigureCaption
    caption_source: str | None
    source_config_id: str
    chunk_id: str | None
    heading: str
    rank: int
    content: str
    formula_indices: tuple[int | None, ...] | None = None

    def restore(self, item: ImageEvidence) -> None:
        item.caption, item.caption_source = self.caption, self.caption_source
        item.status = "chunk" if self.chunk_id else "artifact"
        if self.caption.conflicts:
            item.reason = "caption_conflict"
        if self.chunk_id:
            item.section = RetrievedSection(
                source_config_id=self.source_config_id, source_id=self.hit.publication_id,
                chunk_id=self.chunk_id, heading=self.heading, rank=self.rank, content=self.content,
                metadata={"score_source": "image_reference"}, formula_indices=self.formula_indices,
            )


def snapshot_image_locations(evidence: list[ImageEvidence], sources: list[Source]) -> tuple[ImageLocation, ...]:
    """Retry incomplete, conflicting or temporarily unavailable lookups next time."""
    configs = {source.id: source.sag_source_config_id for source in sources}
    locations = []
    for item in evidence:
        caption, section = item.caption, item.section
        if item.status not in {"chunk", "artifact"}:
            continue
        if section:
            section = _image_section(section, item)
        locations.append(ImageLocation(
            item.hit, caption, item.caption_source, configs[item.hit.source_id],
            section.chunk_id if section else None, section.heading if section else "",
            section.rank if section else 0, section.content if section else "",
            section.formula_indices if section else None,
        ))
    return tuple(locations)


async def _published_documents(sources: list[Source], ids: set[str]) -> dict[str, Document]:
    if not ids:
        return {}
    configs = {source.id: source.sag_source_config_id for source in sources}
    async with SessionLocal() as session:
        rows = await session.execute(
            select(Document, Source.sag_source_config_id)
            .join(Source, Source.id == Document.source_id)
            .where(
                Document.id.in_(ids), Document.source_id.in_(configs),
                Document.has_publication, Source.is_deleting.is_(False),
            )
        )
        return {doc.id: doc for doc, config in rows if configs.get(doc.source_id) == config}


async def image_matches_current(sources: list[Source], matches: list[dict]) -> bool:
    docs = await _published_documents(sources, {item["document_id"] for item in matches})
    return all(
        (doc := docs.get(item["document_id"])) is not None
        and (doc.source_id, doc.sag_source_id) == (item["source_id"], item["publication_id"])
        for item in matches
    )


def _scan_sections(
    items: list[ImageEvidence], sections: list[RetrievedSection], raw: dict[str, str] | None = None,
) -> None:
    """Parse each text once for all selected paths belonging to its sidecar."""
    by_directory: dict[str, list[ImageEvidence]] = defaultdict(list)
    for item in items:
        by_directory[item.assets_dir].append(item)
    for directory, group in by_directory.items():
        paths = {item.hit.image_path for item in group}
        for section in sections:
            original = raw.get(section.chunk_id) if raw and section.chunk_id else None
            clean = image_captions_by_path(section.content, directory, paths)
            full = (
                image_captions_by_path(original, directory, paths)
                if original and original != section.content else {}
            )
            for item in group:
                path = item.hit.image_path
                # A new image-only passage should retain the richest version containing this image.
                candidate = section
                if original and path in full and (path not in clean or len(original) > len(section.content)):
                    candidate = section.model_copy(update={"content": original})
                    # The crop reader addresses the clean chunk. Raw-only math has
                    # no reliable ordinal there if the two sequences disagree.
                    if "$$" in original and display_formulas(original) != display_formulas(section.content):
                        candidate.formula_indices = ()
                item._observe(clean.get(path, []), "chunk", candidate)
                item._observe(full.get(path, []), "raw", candidate)


async def _locate_document_images(
    manager: EngineManager, source: Source, doc: Document, items: list[ImageEvidence],
    upload_dir: str,
) -> None:
    config, publication = source.sag_source_config_id, doc.sag_source_id
    failure = None
    try:
        paths = list(dict.fromkeys(f"{item.assets_dir}/images/{item.hit.image_path}" for item in items))
        chunks, complete = await manager.image_reference_chunks(config, publication, paths, source=source)
        candidates = [
            RetrievedSection(
                source_config_id=config, source_id=publication, chunk_id=chunk.chunk_id,
                heading=chunk.heading, rank=chunk.rank, content=chunk.content,
                metadata={"score_source": "image_reference"},
            )
            for chunk in chunks if chunk.chunk_id and chunk.publication_id == publication
        ]
        raw = {chunk.chunk_id: chunk.raw_content for chunk in chunks if chunk.publication_id == publication}
        _scan_sections(items, candidates, raw)
        if not complete:
            failure = "incomplete", "reference_limit"
    except Exception:  # noqa: BLE001 - a verified publication artifact can still provide a caption
        log.warning("图片原文块读取失败", exc_info=True)
        failure = "unavailable", "reference_lookup_failed"
    if failure:
        for item in items:
            if item.status != "ambiguous":
                item.status, item.reason = failure
                item.section = None
                item.caption, item.caption_source = FigureCaption(conflicts=item.caption.conflicts), None
    missing = [item for item in items if item.needs_artifact]
    if not missing:
        return
    try:
        async with SessionLocal() as session:
            artifact = await resolve_document_image_artifacts(session, manager, source, doc, upload_dir=upload_dir)
        expected = artifact.expected_assets_dir
        if not expected:
            return
        allowed = {expected, legacy_asset_name(expected)}
        missing = [item for item in missing if item.hit.assets_dir in allowed]
        if not missing:
            return
        captions = await asyncio.to_thread(
            image_captions_by_path, artifact.markdown, expected, {item.hit.image_path for item in missing},
        )
        for item in missing:
            item._observe(captions.get(item.hit.image_path, []), "artifact")
    except Exception:  # noqa: BLE001 - do not discard an independent image hit
        log.warning("图片解析件读取失败", exc_info=True)
        for item in missing:
            if item.status == "unmatched":
                item.status, item.reason = "unavailable", "artifact_lookup_failed"


async def resolve_image_evidence(
    manager: EngineManager, sources: list[Source], hits: list[ImageSearchHit],
    sections: list[RetrievedSection], *, upload_dir: str, locations: tuple[ImageLocation, ...] = (),
    documents: dict[str, Document] | None = None, assets_dirs: dict[str, str] | None = None,
) -> list[ImageEvidence]:
    """Only a source/document/publication triple can authorize a body or artifact lookup."""
    by_source = {source.id: source for source in sources}
    docs = documents
    if docs is None:
        docs = await _published_documents(sources, {hit.document_id for hit in hits})
    cached = {location.hit.asset_key: location for location in locations}
    grouped: dict[str, list[ImageEvidence]] = defaultdict(list)
    evidence = []
    for hit in hits:
        doc = docs.get(hit.document_id)
        if (
            doc is None or doc.id != hit.document_id or hit.source_id not in by_source or not hit.publication_id
            or (doc.source_id, doc.sag_source_id) != (hit.source_id, hit.publication_id)
        ):
            continue
        expected = (assets_dirs or {}).get(doc.id)
        if expected and hit.assets_dir not in {expected, legacy_asset_name(expected)}:
            continue
        item = ImageEvidence(hit, by_source[hit.source_id].name, doc.filename, expected_assets_dir=expected)
        location = cached.get(hit.asset_key)
        if location and location.source_config_id == by_source[hit.source_id].sag_source_config_id:
            location.restore(item)
        grouped[doc.id].append(item)
        evidence.append(item)
    for doc_id, items in grouped.items():
        doc = docs[doc_id]
        source = by_source[doc.source_id]
        config = source.sag_source_config_id
        pending = [item for item in items if item.status == "unmatched"]
        # Include newly ranked passages even on cache hits: a second chunk revokes the old binding.
        existing = [
            s for s in sections if s.chunk_id and (s.source_config_id, s.source_id) == (config, doc.sag_source_id)
        ]
        _scan_sections(items, existing)
        pending = [item for item in pending if item.status != "ambiguous"]
        if pending:
            await _locate_document_images(manager, source, doc, pending, upload_dir)
    return evidence


def _key(section: RetrievedSection) -> tuple[str | None, str | None, str | None]:
    return section.source_config_id, section.source_id, section.chunk_id


_EXTRA_IMAGE_SECTIONS = 2
_IMAGE_WINDOW = 1000


def _image_section(section: RetrievedSection, item: ImageEvidence) -> RetrievedSection:
    """Keep actual prose near the figure, never substitute a caption read from another artifact."""
    body = section.content
    indices = section.formula_indices
    if len(body) > _IMAGE_WINDOW:
        start = 0
        dirs = {item.assets_dir, legacy_asset_name(item.assets_dir)}
        for ref in iter_asset_image_references(body):
            if ref.parts and ref.parts[0] in dirs and ref.parts[1] == item.hit.image_path:
                # Citation previews keep only the beginning of this window, even for a final figure.
                start = max(0, ref.offset - _IMAGE_WINDOW // 3)
                break
        body, visible = formula_excerpt(body, start, start + _IMAGE_WINDOW)
        indices = visible if indices is None else tuple(
            indices[i - 1] if i and i <= len(indices) else None for i in visible
        )
    return section.model_copy(update={
        "content": body, "formula_indices": indices, "score": 0.0, "metadata": {"score_source": "image_reference"},
    })


def image_source_records(evidence: list[ImageEvidence], sources: list[Source]) -> list[dict]:
    """Keep a short, unnumbered citation for the final answer, independent of the text budget."""
    by_id = {s.id: s for s in sources}
    records = []
    for item in evidence:
        hit = item.hit
        source = by_id.get(hit.source_id)
        if source is None or not hit.publication_id:
            continue
        config = source.sag_source_config_id
        record = {
            "image_url": hit.image_url, "source_id": source.id, "source_config_id": config,
            "publication_id": hit.publication_id, "document_id": hit.document_id, "chunk_id": None,
            "context_status": item.status, "match_kind": item.match_kind, "input_index": item.input_index,
        }
        section = item.section
        if item.status == "chunk" and section and section.chunk_id and (
            section.source_config_id, section.source_id
        ) == (config, hit.publication_id):
            refs = {config: {"id": source.id, "name": source.name}}
            citation, = build_citations([_image_section(section, item)], refs)
            citation.pop("n")
            record.update(chunk_id=section.chunk_id, citation=citation)
        records.append(record)
    return records


def include_image_sections(
    sections: list[RetrievedSection], evidence: list[ImageEvidence], *, include_partial: bool = False,
) -> list[RetrievedSection]:
    """Append bounded figure context after the final text ranking in every strategy."""
    result = list(sections)
    seen = {_key(s) for s in sections}
    kinds = ("exact", "near_duplicate", "partial_match") if include_partial else ("exact", "near_duplicate")
    for kind in kinds:
        for item in evidence:
            section = item.section
            if item.match_kind != kind or item.status != "chunk" or not section or _key(section) in seen:
                continue
            seen.add(_key(section))
            result.append(_image_section(section, item))
            if len(result) - len(sections) >= _EXTRA_IMAGE_SECTIONS:
                return result
    return result


_IMAGE_ERRORS = {
    "disabled": "当前未启用多模态检索",
    "no_publications": "当前范围内没有可检索的发布版本",
    "attachment_unavailable": "无法读取本次上传的图片",
    "index_incomplete": "当前范围的图片索引尚未建完",
    "index_unavailable": "当前图片索引不可用",
    "embedding": "无法生成图片检索向量",
    "index": "查询图片索引失败",
    "timeout": "图片检索超时",
    "publication_changed": "知识库可见范围或发布版本已变化，原结果失效",
    "generation_changed": "图片索引版本已变化，原结果失效",
}

_IMAGE_LOCATIONS = {
    "chunk": "已定位，可引用本图，暂无正文编号。",
    "artifact": "同版解析件包含此图，未定位到正文块。",
    "incomplete": "正文查找超出上限，无法确认唯一位置。",
    "ambiguous": "多个正文块包含此图，不能指定唯一出处。",
    "unavailable": "图片原文暂时不可用。",
    "unmatched": "未定位到含图正文。",
}

_IMAGE_KINDS = {
    "exact": "已核对图片像素，与用户提供的图片一致。",
    "near_duplicate": "全图高度匹配，不能断言像素一致。",
    "partial_match": "仅局部匹配，不能据此确认整图一致。",
    "similar": "仅作相似图片候选，尚未确认是用户提供的原图。",
}


def image_error_message(error: str) -> str:
    return _IMAGE_ERRORS.get(error, "图片检索未完成")


def _match_description(item: ImageEvidence) -> str:
    description = _IMAGE_KINDS.get(item.match_kind)
    if description:
        return description
    reason = (item.reason or "").removeprefix("query_")
    problem = {
        "byte_limit": "图片文件过大", "pixel_limit": "图片像素数超限", "animated": "不支持动图核验",
        "unsupported_depth": "不支持该图片色深", "timeout": "核验超时", "decoder_unavailable": "解码器不可用",
        "read_error": "图片读取失败", "decode_error": "图片解码失败",
    }.get(reason, "本地图片核验未完成")
    return f"{problem}，无法确认是否为原图。"


def format_image_evidence(
    evidence: list[ImageEvidence], sections: list[RetrievedSection], *,
    offset: int, mode: str, error: str | None, degraded: bool = False, filtered: int = 0, compact: bool = False,
) -> tuple[str, dict[str, Any]]:
    numbers = {}
    for n, section in enumerate(sections, offset + 1):
        numbers.setdefault(_key(section), n)
    labels = {"image_only": "纯图检索", "image_text": "图文融合检索"}
    lines = ["【相关知识库图片（多模态检索）】"]
    matches = []
    compact = compact and not any(item.input_index for item in evidence) and any(
        item.match_kind == "exact" for item in evidence
    )
    for rank, item in enumerate(evidence, 1):
        hit = item.hit
        section = item.section if item.status == "chunk" and item.section and item.section.chunk_id else None
        n = numbers.get(_key(section)) if section else None
        disputed = bool(item.caption.conflicts) or item.status == "ambiguous"
        heading = "" if disputed else hit.heading or (section.heading if section else "")
        title = item.caption.title or ("" if disputed else hit.caption)
        panel = item.caption.panel
        matches.append({
            "rank": rank, "score": hit.score, "source_id": hit.source_id, "source_name": item.source_name,
            "document_id": hit.document_id, "filename": item.filename, "publication_id": hit.publication_id,
            "heading": heading, "caption": title, "panel": panel, "image_url": hit.image_url,
            "context_status": item.status, "caption_source": item.caption_source,
            "match_kind": item.match_kind, "n": n, "routes": [asdict(entry) for entry in item.routes],
            **({"chunk_id": section.chunk_id} if section else {}),
            **({"reason": item.reason} if item.reason else {}),
            **({"input_index": item.input_index} if item.input_index else {}),
        })
        if compact and item.match_kind != "exact":
            continue
        # A split PDF's filename and the closest heading are navigation hints,
        # not verified bibliographic data or a substitute for the figure legend.
        filename = " ".join(item.filename.split())
        source = " ".join(item.source_name.split())
        location = f"知识库：{source}，文件名（仅供定位）：{filename}"
        nearby = "附近标题（层级未核实）：" + " ".join(heading.split()) if heading else ""
        reference = f"对应正文 [{n}]" if n else _IMAGE_LOCATIONS[item.status]
        if compact:
            parts = ("像素一致", location, nearby, item.caption.title, panel, reference)
            lines.append("，".join(part for part in parts if part))
        else:
            # Keep route scores in diagnostics. They are not identity confidence or comparable across routes.
            prefix = f"用户第 {item.input_index} 张图，" if item.input_index else ""
            lines.append(f"{prefix}{_match_description(item)}")
            lines.append(location)
            if nearby:
                lines.append(nearby)
            if item.caption.title:
                lines.append(f"原文图题：{title}")
            elif title:
                lines.append("索引说明：" + " ".join(title.split()))
            if panel:
                lines.append(f"对应子图：{panel}")
            lines.append(reference)
        if item.caption_source == "artifact":
            lines.append("图注由同一发布版本的解析文件补充。")
        if item.caption.conflicts:
            lines.append("原文图注有冲突，不得推测有争议的图题、图号或子图。")
        if not item.caption.title:
            lines.append("缺少可唯一核对的原文图注，请勿推测图名。")
        alt = (panel or item.caption.title or "知识库图片").replace("[", "［").replace("]", "］")
        label = "图源" if item.match_kind == "exact" else "候选图源"
        lines.append(f"{label}：![{alt}]({hit.image_url})")
    if error == "index_incomplete" and matches:
        lines.append("图片索引尚未建完，候选仅限已入库的图片，无法排除仍有其他匹配。")
    elif error:
        lines.append(f"{image_error_message(error)}，无法据此判断有无匹配图片。")
    elif degraded:
        lines.append("部分图片检索未完成，仅能依据可用结果作答。")
    elif not matches:
        if filtered:
            lines.append("未找到足够相似的知识库图片，不能确认原图出处。")
        else:
            lines.append(f"{labels[mode]}没有命中当前范围内的知识库图片。")
    return "\n".join(lines), {
        "image_mode": mode, "image_count": len(matches), "image_matches": matches, "image_error": error,
    }
