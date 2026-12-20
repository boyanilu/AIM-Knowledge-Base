"""Bind ranked image hits to evidence in the same published document."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import select

from sag_api.core.db import SessionLocal
from sag_api.core.logging import get_logger
from sag_api.db.models import Document, Source
from sag_api.parsing.image_captions import FigureCaption, image_captions
from sag_api.parsing.mineru_artifacts import iter_asset_image_references, legacy_asset_name
from sag_api.sag import EngineManager, RetrievedSection
from sag_api.sag.image_vectors import ImageSearchHit
from sag_api.services.chat_image_retrieval import ImageRank
from sag_api.services.document_image_artifacts import resolve_document_image_artifacts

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

    def _bind(
        self, captions: list[FigureCaption], origin: str, section: RetrievedSection | None = None,
    ) -> None:
        """Supplement a unique reference without moving its existing citation."""
        if not captions or self.status == "ambiguous":
            return
        if len(captions) != 1 or (
            section and self.section and self.section.chunk_id != section.chunk_id
        ):
            self.section = None
            self.status = "ambiguous"
            self.caption, self.caption_source = FigureCaption(), None
            return
        self.section = self.section or section
        self.status = "chunk" if self.section else "artifact"
        old, new = self.caption, captions[0]
        if any(
            left and right and left.split() != right.split()
            for left, right in ((old.title, new.title), (old.marker, new.marker), (old.panel, new.panel))
        ):
            # The path still identifies the chunk, but the descriptions disagree.
            self.caption, self.caption_source = FigureCaption(), None
            self.status = "ambiguous"
            return
        if (new.title and not old.title) or (new.panel and not old.panel):
            self.caption_source = origin
        self.caption = FigureCaption(old.title or new.title, old.panel or new.panel, old.marker or new.marker)

    def locate(self, candidates: list[RetrievedSection], raw: dict[str, str] | None = None) -> bool:
        """Stop when complete or ambiguous. A path by itself still needs a caption lookup."""
        for section in candidates:
            if not section.chunk_id or section.source_id != self.hit.publication_id:
                continue
            captions = image_captions(section.content, self.hit.assets_dir, self.hit.image_path)
            original = raw.get(section.chunk_id) if raw else None
            raw_captions = []
            if original and original != section.content:
                raw_captions = image_captions(original, self.hit.assets_dir, self.hit.image_path)
                # For a new direct reference, keep the fuller original if it
                # contains this image. _bind never replaces an existing text hit.
                if raw_captions and (not captions or len(original) > len(section.content)):
                    section = section.model_copy(update={"content": original})
            self._bind(captions, "chunk", section)
            self._bind(raw_captions, "raw", section)
            if self.status == "ambiguous":
                return True
        return bool(self.caption.title and (not self.caption.marker or self.caption.panel))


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

    def restore(self, item: ImageEvidence, sections: list[RetrievedSection]) -> None:
        item.caption, item.caption_source = self.caption, self.caption_source
        item.status = "chunk" if self.chunk_id else "artifact"
        if self.chunk_id:
            item.section = RetrievedSection(
                source_config_id=self.source_config_id, source_id=self.hit.publication_id,
                chunk_id=self.chunk_id, heading=self.heading, rank=self.rank, content=self.content,
                metadata={"score_source": "image_reference"},
            )
        # A newly retrieved text passage can resolve a document-only match,
        # or introduce a second reference that invalidates a previous caption.
        item.locate([s for s in sections if s.source_config_id == self.source_config_id])


def snapshot_image_locations(evidence: list[ImageEvidence], sources: list[Source]) -> tuple[ImageLocation, ...]:
    """Retry incomplete, conflicting or temporarily unavailable lookups next time."""
    configs = {source.id: source.sag_source_config_id for source in sources}
    locations = []
    for item in evidence:
        caption, section = item.caption, item.section
        if item.status not in {"chunk", "artifact"} or not caption.title or (caption.marker and not caption.panel):
            continue
        locations.append(ImageLocation(
            item.hit, caption, item.caption_source, configs[item.hit.source_id],
            section.chunk_id if section else None, section.heading if section else "",
            section.rank if section else 0, section.content if section else "",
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


async def _locate_document_images(
    manager: EngineManager, source: Source, doc: Document, items: list[ImageEvidence],
    sections: list[RetrievedSection], upload_dir: str,
) -> None:
    config, publication = source.sag_source_config_id, doc.sag_source_id
    existing = [s for s in sections if s.chunk_id and (s.source_config_id, s.source_id) == (config, publication)]
    missing = [item for item in items if not item.locate(existing)]
    if not missing:
        return
    try:
        paths = [f"{item.hit.assets_dir}/images/{item.hit.image_path}" for item in missing]
        chunks = await manager.image_reference_chunks(config, publication, paths, source=source)
        candidates = [
            RetrievedSection(
                source_config_id=config, source_id=publication, chunk_id=chunk.chunk_id,
                heading=chunk.heading, rank=chunk.rank, content=chunk.content,
                metadata={"score_source": "image_reference"},
            )
            for chunk in chunks if chunk.chunk_id and chunk.publication_id == publication
        ]
        raw = {chunk.chunk_id: chunk.raw_content for chunk in chunks if chunk.publication_id == publication}
        missing = [item for item in missing if not item.locate(candidates, raw)]
    except Exception:  # noqa: BLE001 - a verified publication artifact can still provide a caption
        log.warning("图片原文块读取失败", exc_info=True)
    if not missing:
        return
    try:
        async with SessionLocal() as session:
            artifact = await resolve_document_image_artifacts(session, manager, source, doc, upload_dir=upload_dir)
        expected = artifact.expected_assets_dir
        for item in missing:
            if not expected or item.hit.assets_dir not in {expected, legacy_asset_name(expected)}:
                continue
            captions = await asyncio.to_thread(image_captions, artifact.markdown, expected, item.hit.image_path)
            item._bind(captions, "artifact")
    except Exception:  # noqa: BLE001 - do not discard an independent image hit
        log.warning("图片解析件读取失败", exc_info=True)
        for item in missing:
            if item.status == "unmatched":
                item.status = "unavailable"


async def resolve_image_evidence(
    manager: EngineManager, sources: list[Source], hits: list[ImageSearchHit],
    sections: list[RetrievedSection], *, upload_dir: str, locations: tuple[ImageLocation, ...] = (),
) -> list[ImageEvidence]:
    """Only a source/document/publication triple can authorize a body or artifact lookup."""
    by_source = {source.id: source for source in sources}
    docs = await _published_documents(sources, {hit.document_id for hit in hits})
    cached = {location.hit: location for location in locations}
    grouped: dict[str, list[ImageEvidence]] = defaultdict(list)
    evidence = []
    for hit in hits:
        doc = docs.get(hit.document_id)
        if doc is None or (doc.source_id, doc.sag_source_id) != (hit.source_id, hit.publication_id):
            continue
        item = ImageEvidence(hit, by_source[hit.source_id].name, doc.filename)
        location = cached.get(hit)
        if location and location.source_config_id == by_source[hit.source_id].sag_source_config_id:
            location.restore(item, sections)
        else:
            grouped[doc.id].append(item)
        evidence.append(item)
    for doc_id, items in grouped.items():
        doc = docs[doc_id]
        await _locate_document_images(manager, by_source[doc.source_id], doc, items, sections, upload_dir)
    return evidence


def _key(section: RetrievedSection) -> tuple[str | None, str | None, str | None]:
    return section.source_config_id, section.source_id, section.chunk_id


_EXTRA_IMAGE_SECTIONS = 2
_IMAGE_WINDOW = 1000


def _image_excerpt(section: RetrievedSection, item: ImageEvidence) -> str:
    """Keep actual prose near the figure, never substitute a caption read from another artifact."""
    body = section.content
    if len(body) <= _IMAGE_WINDOW:
        return body
    dirs = {item.hit.assets_dir, legacy_asset_name(item.hit.assets_dir)}
    for ref in iter_asset_image_references(body):
        if ref.parts and ref.parts[0] in dirs and ref.parts[1] == item.hit.image_path:
            lines = body.split("\n")
            position = sum(len(line) + 1 for line in lines[:ref.line_index])
            start = max(0, min(position - _IMAGE_WINDOW // 3, len(body) - _IMAGE_WINDOW))
            return body[start:start + _IMAGE_WINDOW]
    return body[:_IMAGE_WINDOW]


def include_image_sections(
    sections: list[RetrievedSection], evidence: list[ImageEvidence],
) -> list[RetrievedSection]:
    """Append bounded figure context after the final text ranking in every strategy."""
    result = list(sections)
    seen = {_key(s) for s in sections}
    for item in evidence:
        section = item.section
        if item.match_kind != "exact" or item.status != "chunk" or not section or _key(section) in seen:
            continue
        seen.add(_key(section))
        result.append(section.model_copy(update={
            "content": _image_excerpt(section, item), "score": 0.0, "metadata": {"score_source": "image_reference"},
        }))
        if len(result) - len(sections) >= _EXTRA_IMAGE_SECTIONS:
            break
    return result


def format_image_evidence(
    evidence: list[ImageEvidence], sections: list[RetrievedSection], *,
    offset: int, mode: str, error: str | None, degraded: bool = False, filtered: int = 0, compact: bool = False,
) -> tuple[str, dict[str, Any]]:
    numbers = {_key(s): n for n, s in enumerate(sections, offset + 1)}
    labels = {"image_only": "纯图检索", "image_text": "图文融合检索"}
    lines = ["【相关知识库图片（多模态检索）】"]
    matches = []
    compact = compact and any(item.match_kind == "exact" for item in evidence)
    for rank, item in enumerate(evidence, 1):
        hit = item.hit
        n = numbers.get(_key(item.section)) if item.section and item.status == "chunk" else None
        heading = hit.heading or (item.section.heading if item.section else "")
        title = item.caption.title or hit.caption
        panel = item.caption.panel
        alt = (panel or title or heading or "知识库图片").replace("]", "］")
        matches.append({
            "rank": rank, "score": hit.score, "source_id": hit.source_id, "source_name": item.source_name,
            "document_id": hit.document_id, "filename": item.filename, "publication_id": hit.publication_id,
            "heading": heading, "caption": title, "panel": panel, "image_url": hit.image_url,
            "context_status": item.status, "caption_source": item.caption_source,
            "match_kind": item.match_kind, "n": n, "routes": [asdict(entry) for entry in item.routes],
        })
        if compact:
            if item.match_kind == "exact":
                reference = f"对应正文 [{n}]" if n else "无正文编号"
                parts = ("像素一致", item.source_name, item.filename, heading, f"{title} {panel}".strip(), reference)
                lines.append("，".join(part for part in parts if part) + "。")
                if item.caption_source == "artifact":
                    lines.append("原文图注由同版本解析文件提供。")
                lines.append(f"![{alt}]({hit.image_url})")
            continue
        scores = "，".join(
            f"{labels[entry.mode]}第 {entry.rank} 名，相似度 {entry.score:.4f}" for entry in item.routes
        )
        if not scores:
            scores = f"{labels[mode]}，相似度 {hit.score:.4f}"
        lines.append(f"图片候选 {rank}，{scores}。")
        if item.match_kind == "exact":
            lines.append("已核对图片像素，与用户提供的图片一致。")
        else:
            lines.append("仅作相似图片候选，尚未确认是用户提供的原图。")
        lines.append(f"知识库：{item.source_name}，文档文件名：{item.filename}")
        if heading:
            lines.append(f"原文章节：{heading}")
        if item.caption.title:
            lines.append(f"原文图题：{title}")
        elif hit.caption:
            lines.append(f"索引说明：{hit.caption}")
        if panel:
            lines.append(f"对应子图：{panel}")
        if item.caption_source == "artifact" and item.section:
            lines.append("图注由同一发布版本的解析文件补充，正文编号指向图片所在段落。")
        if n:
            lines.append(f"对应正文 [{n}]")
        elif item.status == "artifact":
            lines.append("图注来自该文档的发布解析件，无正文编号。")
        if not item.caption.title:
            lines.append("缺少可唯一核对的原文图注，请勿推测图名。")
        lines.append(f"![{alt}]({hit.image_url})")
    if error:
        lines.append("图片检索未完成，无法据此判断有无匹配图片。")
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
