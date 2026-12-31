"""Resolve citations against the exact publication that supplied the evidence."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import file_digest, sha256
from io import BytesIO
from pathlib import Path
from typing import Literal

from sqlalchemy import and_, case, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import settings
from sag_api.core.errors import ConflictError, NotFoundError, ValidationError
from sag_api.core.paths import long_path, resolved_path, source_location, storage_id
from sag_api.db.models import Document, Job, OctxInstallation, Source
from sag_api.enums import DocumentStatus, OctxInstallationStatus
from sag_api.parsing.document_paths import is_parsed_only, is_publication_directory, original_name
from sag_api.parsing.formulas import display_formulas, formula_image_path, formula_labels
from sag_api.parsing.image_captions import image_captions
from sag_api.parsing.mineru_artifacts import (
    iter_asset_image_references,
    legacy_asset_name,
    parse_source_asset_url,
    rewrite_api_image_links,
    source_asset_url,
)
from sag_api.parsing.text import TextDecodingError, decode_text_bytes, normalize_newlines
from sag_api.sag import ChunkInfo, EngineManager, RetrievedSection
from sag_api.sag.image_candidates import read_image_bytes
from sag_api.schemas.chunk import CitationDocument, CitationLocation, CitationPreview
from sag_api.schemas.search import SearchResponse
from sag_api.services.document_image_artifacts import published_image_assets, resolve_published_asset_path
from sag_api.services.outline_service import markdown_heading_lines, normalize_heading
from sag_api.services.retrieval_service import get_published_chunk

PreviewView = Literal["markdown", "original", "pdf"]
_PARTITION = case((Document.is_active, Source.sag_source_config_id), else_=OctxInstallation.sag_source_config_id)


@dataclass(frozen=True, slots=True)
class CitationTarget:
    document: Document
    partition: str

    def descriptor(self) -> CitationDocument:
        doc = self.document
        # A pending reprocess can change control_revision while the same body is public.
        identity = (doc.source_id, doc.id, self.partition, doc.sag_source_id, doc.published_operation_id or "")
        return CitationDocument(
            document_id=doc.id, filename=doc.filename,
            revision=sha256("\0".join(identity).encode()).hexdigest(),
        )


async def attach_citations(
    session: AsyncSession, sections: list[RetrievedSection], response: SearchResponse,
) -> None:
    """Resolve a connector search in one query, before losing the engine publication IDs."""
    pairs = [(hit.source_id, raw.source_id) for hit, raw in zip(response.sections, sections, strict=True)]
    pairs.extend((hit.source_id, hit.publication_id) for hit in response.images)
    keys = {(sid, pub) for sid, pub in pairs if sid and pub}
    if not keys:
        return
    rows = await session.execute(
        select(Document, Source.sag_source_config_id)
        .join(Source, Source.id == Document.source_id)
        .where(
            Document.has_publication, Source.is_deleting.is_(False),
            tuple_(Document.source_id, Document.sag_source_id).in_(keys),
        )
    )
    targets: dict[tuple[str, str], CitationTarget | None] = {}
    for doc, partition in rows:
        key = doc.source_id, doc.sag_source_id
        targets[key] = CitationTarget(doc, partition) if key not in targets else None
    for hit, raw in zip(response.sections, sections, strict=True):
        target = targets.get((hit.source_id, raw.source_id))
        if target and target.partition == raw.source_config_id:
            hit.citation = target.descriptor()
    for image in response.images:
        target = targets.get((image.source_id, image.publication_id))
        if target and target.document.id == image.document_id:
            image.citation = target.descriptor()


def _visible_documents(source_id: str):
    # A retained installation can share a physical partition with local uploads.
    # Only its own imported publications survive a switch, until retention expires.
    retained = and_(
        Document.is_active.is_(False), Document.control_revision > 0, Document.sag_source_id != "",
        Document.status.not_in((DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED)),
        OctxInstallation.source_id == source_id,
        OctxInstallation.status == OctxInstallationStatus.RETAINED,
        OctxInstallation.retain_until > datetime.now(UTC),
    )
    return (
        select(Document, _PARTITION).select_from(Document)
        .join(Source, Source.id == Document.source_id)
        .outerjoin(OctxInstallation, OctxInstallation.id == Document.octx_installation_id)
        .where(
            Document.source_id == source_id, Source.is_deleting.is_(False),
            or_(Document.has_publication, retained),
        )
        .execution_options(populate_existing=True)
    )


async def _target(session: AsyncSession, source_id: str, condition) -> CitationTarget:
    rows = (await session.execute(_visible_documents(source_id).where(condition).limit(2))).all()
    if len(rows) != 1:
        raise NotFoundError("引用的文档版本不存在或已过期")
    return CitationTarget(*rows[0])


async def citation_chunk(
    session: AsyncSession, source: Source, chunk_id: str, engine: EngineManager,
    *, citation_for_formulas_only: bool = False,
) -> tuple[ChunkInfo, CitationTarget | None]:
    """Both the chunk reader and the preview use the same publication barrier."""
    if await session.scalar(select(Source.is_deleting).where(Source.id == source.id)) is not False:
        raise NotFoundError("原文分块不存在")
    chunk = await get_published_chunk(engine, source, chunk_id)
    partition = source.sag_source_config_id
    if chunk is None:
        retained = await session.execute(
            _visible_documents(source.id)
            .with_only_columns(OctxInstallation.sag_source_config_id, Document.sag_source_id)
            .where(Document.is_active.is_(False))
            .order_by(OctxInstallation.activated_at.desc())
        )
        by_partition: dict[str, list[str]] = {}
        for key, publication in retained:
            by_partition.setdefault(key, []).append(publication)
        for partition, publications in by_partition.items():
            candidate = await engine.get_chunk(partition, chunk_id, source=source, source_ids=tuple(publications))
            if candidate is not None and candidate.publication_id in publications:
                chunk = candidate
                break
    if chunk is None and source.active_snapshot_id:
        from sag_api.services.snapshot_citations import restored_citation

        chunk = await restored_citation(session, source, chunk_id, engine)
        partition = source.sag_source_config_id
    if chunk is None:
        raise NotFoundError("原文分块不存在")
    # A plain text preview needs a revision only if it offers formula checks.
    if not chunk.publication_id or (citation_for_formulas_only and "$$" not in chunk.content):
        if await session.scalar(select(Source.is_deleting).where(Source.id == source.id)) is not False:
            raise NotFoundError("原文分块不存在")
        return chunk, None
    target = await _target(
        session, source.id, and_(Document.sag_source_id == chunk.publication_id, _PARTITION == partition),
    )
    return chunk, target


def _image_chunk_markdown(
    chunk: ChunkInfo, source_id: str, assets_dir: str, image_path: str, image_url: str,
) -> str:
    """Only an actual embedded image can supply a preview, never a filename in prose."""
    allowed = {assets_dir, legacy_asset_name(assets_dir)}
    raw = chunk.original_raw_content or chunk.raw_content
    for body in (chunk.content, raw):
        ref = next((
            ref for ref in iter_asset_image_references(body)
            if ref.parts and ref.parts[0] in allowed and ref.parts[1] == image_path
        ), None)
        if ref is None:
            continue
        visible = rewrite_api_image_links(
            chunk.content, source_id, chunk.publication_id, expected_assets_dir=assets_dir,
        )
        if body == chunk.content and not ref.html:
            # Old index entries may still point at the authorized legacy spelling.
            canonical = source_asset_url(source_id, chunk.publication_id, assets_dir, image_path)
            return visible if canonical == image_url else visible.replace(canonical, image_url)
        # The web renderer does not render raw HTML tables. Expose only the
        # verified marker and its caption, never the entire original raw field.
        alt = " ".join(ref.alt.split())[:240].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        parts = [f"![{alt}]({image_url})"]
        if body != chunk.content:
            caption = image_captions(body, assets_dir, image_path)[0]
            parts.extend((caption.title, caption.panel))
        parts.append(visible)
        return "\n\n".join(part for part in parts if part)
    raise NotFoundError("原文分块不包含该图片")


async def image_chunk_content(
    session: AsyncSession, source: Source, engine: EngineManager, chunk: ChunkInfo,
    target: CitationTarget | None, image_url: str,
) -> tuple[str, str]:
    """Return the verified Markdown and image URL so the reader can highlight the restored asset."""
    parts = parse_source_asset_url(image_url)
    # Retained text may still be read. The asset endpoint only serves active
    # publications; never borrow a matching identifier from a different partition.
    if (
        target is None or not target.document.has_publication or not parts or not parts[1]
        or not chunk.publication_id or parts[0] != source.id or source_asset_url(*parts) != image_url
        or parts[1] not in (chunk.publication_id, chunk.archived_publication_id)
    ):
        raise NotFoundError("图片与引用的文档版本不符")
    _, requested, assets_dir, image_path = parts
    info = target.descriptor()
    storage_path = target.document.storage_path
    current_target = and_(Document.id == info.document_id, Document.has_publication)
    if chunk.archived_publication_id:
        # A newly published snapshot can invalidate the old ID without changing this file.
        current_target = and_(
            current_target, Source.active_snapshot_id == source.active_snapshot_id,
            Source.snapshot_revision == source.snapshot_revision, Source.hidden.is_(False),
        )
    artifacts = await published_image_assets(
        session, source, chunk.publication_id, upload_dir=settings.upload_dir, engine_manager=engine,
    )
    expected = artifacts.expected_assets_dir
    if not expected or assets_dir not in (expected, legacy_asset_name(expected)):
        raise NotFoundError("引用的图片资源不存在或已过期")
    if requested != chunk.publication_id:
        image_url = source_asset_url(source.id, chunk.publication_id, expected, image_path)
    content = _image_chunk_markdown(chunk, source.id, expected, image_path, image_url)

    def check_file() -> None:
        path = resolve_published_asset_path(artifacts, source, assets_dir, image_path, upload_dir=settings.upload_dir)
        if path:
            with long_path(path).open("rb") as stream:
                if stream.read(1):
                    return
        raise NotFoundError("引用的图片资源不可用")

    try:
        await asyncio.to_thread(check_file)
    except OSError as exc:
        raise NotFoundError("引用的图片资源不可用") from exc
    current = await _target(session, source.id, current_target)
    if current.descriptor().revision != info.revision or current.document.storage_path != storage_path:
        raise NotFoundError("引用的图片版本已变更")
    return content, image_url


@dataclass(frozen=True, slots=True)
class FormulaImage:
    data: bytes
    media_type: str
    publication: tuple[str, str, str, str, str | None]
    recognized_text: str


async def read_formula_image(
    session: AsyncSession, source: Source, engine: EngineManager, chunk_id: str, index: int,
    *, revision: str | None = None, publication: str | None = None,
) -> FormulaImage:
    """Read one crop from the active publication. Neither caller supplies a file path."""
    chunk, target = await citation_chunk(session, source, chunk_id, engine)
    if not target or not target.document.has_publication or not chunk.publication_id:
        raise NotFoundError("引用没有可用的公式原图")
    info = target.descriptor()
    if (revision and revision != info.revision) or (publication and publication != chunk.publication_id):
        raise ConflictError("引用版本已变更，请重新检索")
    formulas = display_formulas(chunk.content)
    if not 1 <= index <= len(formulas):
        raise NotFoundError(f"该片段中有 {len(formulas)} 个独立公式，请检查序号")
    storage_path = target.document.storage_path
    artifacts = await published_image_assets(
        session, source, chunk.publication_id, upload_dir=settings.upload_dir, engine_manager=engine,
    )

    def read_crop() -> tuple[bytes, str]:
        from PIL import Image

        assets = artifacts.expected_assets_dir
        if not assets or not artifacts.published_parent or artifacts.native_markdown:
            raise NotFoundError("该文档没有公式原图")
        image = formula_image_path(artifacts.published_parent / assets, formulas, index)
        path = image and resolve_published_asset_path(artifacts, source, assets, image, upload_dir=settings.upload_dir)
        if not path:
            raise NotFoundError("无法确定该公式对应的原图，请核对原件")
        try:
            data = read_image_bytes(path)
            with Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP", "GIF")) as img:
                mime = Image.MIME[img.format]
                img.verify()
            return data, mime
        except (OSError, ValueError, SyntaxError, EOFError, KeyError, Image.DecompressionBombError) as exc:
            raise NotFoundError("公式原图不可用") from exc

    data, mime = await asyncio.to_thread(read_crop)
    current = await _target(session, source.id, and_(Document.id == info.document_id, Document.has_publication))
    if current.descriptor().revision != info.revision or current.document.storage_path != storage_path:
        raise ConflictError("引用版本已变更，请重新检索")
    return FormulaImage(
        data=data,
        media_type=mime,
        publication=(
            source.id, chunk.publication_id, current.partition,
            info.document_id, current.document.published_operation_id,
        ),
        recognized_text=formulas[index - 1],
    )


def locate_chunk(markdown: str, chunk: ChunkInfo | None) -> CitationLocation:
    """Use exact matches or a unique section. Never guess a line from chunk rank."""
    if chunk is None:
        return CitationLocation()
    heading = chunk.heading
    needle = normalize_newlines(chunk.raw_content).strip()
    # Some versions store normalized chunk content in the article. A repeated
    # table header, however, would incorrectly identify the first row group.
    if not needle or (not chunk.source_span and needle not in markdown):
        needle = normalize_newlines(chunk.content).strip()

    def exact(start: int) -> CitationLocation:
        line = 1 + markdown.count("\n", 0, start)
        return CitationLocation(
            match="exact", start_line=line, end_line=line + needle.count("\n"), heading=heading,
        )

    if needle and chunk.source_span:
        start, end = chunk.source_span
        if 0 <= start < end <= len(markdown) and markdown[start:end].strip() == needle:
            return exact(markdown.index(needle, start, end))
    if needle:
        start = markdown.find(needle)
        if start >= 0 and markdown.find(needle, start + 1) == -1:
            return exact(start)
    if heading:
        headings = markdown_heading_lines(markdown)
        key = normalize_heading(heading)
        matching = [(n, level) for n, level, title in headings if title == key]
        if len(matching) == 1:
            line, level = matching[0]
            stop = next((n for n, depth, _ in headings if n > line and depth <= level), None)
            lines = markdown.split("\n")
            section = "\n".join(lines[line - 1:stop - 1 if stop else None])
            index = section.find(needle)
            if needle and index >= 0 and section.find(needle, index + 1) == -1:
                return exact(sum(len(text) + 1 for text in lines[:line - 1]) + index)
            return CitationLocation(match="heading", start_line=line, heading=heading)
    return CitationLocation(heading=heading)


def _original(doc: Document) -> Path | None:
    """Only committed upload and reprocess inputs can be original files."""
    if is_parsed_only(doc) or not doc.storage_path:
        return None
    try:
        root, path = source_location(settings.upload_dir, doc.source_id, doc.storage_path)
        if resolved_path(path) != path:
            return None
        uploaded = path.parent == root and path.name == f"{doc.id}_{doc.filename}"
        managed = path == root / storage_id(doc.id) / original_name(doc.filename)
        names = {doc.filename, original_name(doc.filename)}
        markdown = path.suffix.lower() in {".md", ".markdown"}
        if markdown:
            # Reprocessing preserves a legacy Markdown basename for its relative image references.
            names.add(f"{doc.id}_{doc.filename}")
        if doc.snapshot_origin_id and (path.parent.name == "version" or markdown):
            # A restored upload keeps the original document's UUID prefix.
            names.add(f"{doc.snapshot_origin_id}_{doc.filename}")
        snapshot = is_publication_directory(path.parent, root, doc.id) and path.name in names
        if not (uploaded or managed or snapshot) or not long_path(path).is_file():
            return None
        if path.suffix.lower() == ".pdf":
            with long_path(path).open("rb") as stream:
                return path if b"%PDF-" in stream.read(1024) else None
        return path if path.suffix.lower() in {".md", ".markdown"} else None
    except (OSError, RuntimeError, ValueError):
        return None


def _read_original(path: Path, digest: str | None) -> Path | str:
    try:
        if path.suffix.lower() == ".pdf":
            if digest:
                with long_path(path).open("rb") as stream:
                    if file_digest(stream, "sha256").hexdigest() != digest:
                        raise ConflictError("原始 PDF 与引用版本不一致")
            return path
        data = long_path(path).read_bytes()
        if digest and sha256(data).hexdigest() != digest:
            raise ConflictError("原始 Markdown 与引用版本不一致")
        return decode_text_bytes(data).text
    except OSError as exc:
        raise NotFoundError("原始文件不可用") from exc
    except TextDecodingError as exc:
        raise ValidationError("原始 Markdown 编码识别失败") from exc


async def citation_preview(
    session: AsyncSession, source: Source, engine: EngineManager, *, revision: str,
    view: PreviewView, chunk_id: str | None = None, document_id: str | None = None,
) -> CitationPreview | Path:
    if chunk_id is not None:
        chunk, target = await citation_chunk(session, source, chunk_id, engine)
        if target is None:
            raise NotFoundError("原文分块没有可用的文档版本")
    else:
        chunk = None
        target = await _target(session, source.id, Document.id == document_id)
    info = target.descriptor()
    if revision != info.revision:
        raise ConflictError("引用版本已变更，请重新检索")
    doc = target.document
    storage_path = doc.storage_path
    original = await asyncio.to_thread(_original, doc)
    pdf = original is not None and original.suffix.lower() == ".pdf"
    if view == "markdown":
        body = await engine.get_document_markdown(target.partition, doc.sag_source_id, source=source)
        if not body:
            raise NotFoundError("已发布的 Markdown 不可用")
    else:
        if original is None or (view == "pdf") != pdf:
            raise NotFoundError("引用的文档没有可用的对应原件")
        # Restored snapshots may lack the original processing request.
        digest = None
        if doc.published_operation_id:
            request = Job.payload["process_request"]
            digest = await session.scalar(select(request["source"]["original_sha256"].as_string()).where(
                Job.document_id == doc.id, request["context"]["operation_id"].as_string() == doc.published_operation_id,
            ))
        body = await asyncio.to_thread(_read_original, original, digest)

    current = await _target(session, source.id, Document.id == info.document_id)
    if current.descriptor().revision != revision or current.document.storage_path != storage_path:
        raise ConflictError("引用版本已变更，请重新检索")
    if isinstance(body, Path):
        return body
    markdown = normalize_newlines(body)
    return CitationPreview(
        **info.model_dump(), location=locate_chunk(markdown, chunk), image_publication=doc.sag_source_id,
        formula_labels=formula_labels(chunk.content) if chunk and view == "markdown" and doc.has_publication else [],
        markdown=rewrite_api_image_links(markdown, source.id, doc.sag_source_id) if view == "markdown" else markdown,
        has_pdf=pdf, has_original_markdown=original is not None and not pdf,
    )
