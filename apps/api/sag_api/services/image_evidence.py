"""Bind ranked image hits to evidence in the same published document."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from sag_api.core.db import SessionLocal
from sag_api.core.logging import get_logger
from sag_api.db.models import Document, Source
from sag_api.parsing.image_captions import FigureCaption, image_captions
from sag_api.parsing.mineru_artifacts import legacy_asset_name
from sag_api.sag import EngineManager, RetrievedSection
from sag_api.sag.image_vectors import ImageSearchHit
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

    def locate(self, candidates: list[RetrievedSection], raw: dict[str, str] | None = None) -> bool:
        matches = []
        for section in candidates:
            texts = [section.content]
            if raw and section.chunk_id and (original := raw.get(section.chunk_id)) and original != section.content:
                texts.append(original)
            for text in texts:
                captions = image_captions(text, self.hit.assets_dir, self.hit.image_path)
                if captions:
                    matches.extend((section, caption) for caption in captions)
                    break
        if len(matches) == 1:
            self.section, self.caption = matches[0]
            self.status = "chunk"
        elif matches:
            self.status = "ambiguous"
        return bool(matches)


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
        chunks = await manager.image_reference_chunks(
            config, publication, [item.hit.image_path for item in missing], source=source,
        )
        candidates = [
            RetrievedSection(
                source_config_id=config, source_id=publication, chunk_id=chunk.chunk_id,
                heading=chunk.heading, rank=chunk.rank, content=chunk.content or chunk.raw_content,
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
            if len(captions) == 1:
                item.caption = captions[0]
                item.status = "artifact"
            elif captions:
                item.status = "ambiguous"
    except Exception:  # noqa: BLE001 - do not discard an independent image hit
        log.warning("图片解析件读取失败", exc_info=True)
        for item in missing:
            item.status = "unavailable"


async def resolve_image_evidence(
    manager: EngineManager, sources: list[Source], hits: list[ImageSearchHit],
    sections: list[RetrievedSection], *, upload_dir: str,
) -> list[ImageEvidence]:
    """Only a source/document/publication triple can authorize a body or artifact lookup."""
    by_source = {source.id: source for source in sources}
    docs = await _published_documents(sources, {hit.document_id for hit in hits})
    grouped: dict[str, list[ImageEvidence]] = defaultdict(list)
    evidence = []
    for hit in hits:
        doc = docs.get(hit.document_id)
        if doc is None or (doc.source_id, doc.sag_source_id) != (hit.source_id, hit.publication_id):
            continue
        item = ImageEvidence(hit, by_source[hit.source_id].name, doc.filename)
        grouped[doc.id].append(item)
        evidence.append(item)
    for doc_id, items in grouped.items():
        doc = docs[doc_id]
        await _locate_document_images(manager, by_source[doc.source_id], doc, items, sections, upload_dir)
    return evidence


def _key(section: RetrievedSection) -> tuple[str | None, str | None, str | None]:
    return section.source_config_id, section.source_id, section.chunk_id


def include_image_sections(
    sections: list[RetrievedSection], evidence: list[ImageEvidence], *, limit: int, is_jev: bool,
) -> list[RetrievedSection]:
    """Keep JEV's ordered list intact. Direct image references have no text ranking score."""
    existing = {_key(s): s for s in sections}
    direct = {}
    for item in evidence:
        section = item.section
        if section is None:
            continue
        key = _key(section)
        if key not in existing:
            excerpt = "\n".join(filter(None, (item.caption.title, item.caption.panel)))
            section = section.model_copy(update={"content": excerpt or section.content[:600]})
        direct.setdefault(key, existing.get(key, section))
    if is_jev:
        return sections + [s for key, s in direct.items() if key not in existing]
    return [*direct.values(), *(s for s in sections if _key(s) not in direct)][:limit]


def format_image_evidence(
    evidence: list[ImageEvidence], sections: list[RetrievedSection], *,
    offset: int, mode: str, error: str | None,
) -> tuple[str, dict[str, Any]]:
    numbers = {_key(s): n for n, s in enumerate(sections, offset + 1)}
    label = "纯图检索" if mode == "image_only" else "图文融合检索"
    lines = ["【相关知识库图片（多模态检索）】"]
    matches = []
    for rank, item in enumerate(evidence, 1):
        hit = item.hit
        n = numbers.get(_key(item.section)) if item.section else None
        heading = hit.heading or (item.section.heading if item.section else "")
        title = item.caption.title or hit.caption
        panel = item.caption.panel
        alt = (panel or title or heading or "知识库图片").replace("]", "］")
        lines.append(f"图片候选 {rank}，{label}，相似度 {hit.score:.4f}。")
        lines.append(f"知识库：{item.source_name}，文档文件名：{item.filename}")
        if heading:
            lines.append(f"原文章节：{heading}")
        if item.caption.title:
            lines.append(f"原文图题：{title}")
        elif hit.caption:
            lines.append(f"索引说明：{hit.caption}")
        if panel:
            lines.append(f"对应子图：{panel}")
        if n:
            lines.append(f"对应正文 [{n}]")
        elif item.status == "artifact":
            lines.append("图注来自该文档的发布解析件，无正文编号。")
        if not item.caption.title:
            lines.append("缺少可唯一核对的原文图注，仅作相似图片候选。")
        lines.append(f"![{alt}]({hit.image_url})")
        matches.append({
            "rank": rank, "score": hit.score, "source_id": hit.source_id, "source_name": item.source_name,
            "document_id": hit.document_id, "filename": item.filename, "publication_id": hit.publication_id,
            "heading": heading, "caption": title, "panel": panel, "image_url": hit.image_url,
            "context_status": item.status, "n": n,
        })
    if error:
        lines.append("图片检索未完成，无法据此判断有无匹配图片。")
    elif not matches:
        lines.append(f"{label}没有命中当前范围内的知识库图片。")
    return "\n".join(lines), {
        "image_mode": mode, "image_count": len(matches), "image_matches": matches, "image_error": error,
    }
