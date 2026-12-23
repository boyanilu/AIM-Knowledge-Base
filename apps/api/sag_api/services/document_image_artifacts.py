"""Read image inputs owned by one visible publication without running a parser."""

from __future__ import annotations

import asyncio
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import Row, and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.errors import ValidationError
from sag_api.core.paths import long_path, resolved_path, storage_id
from sag_api.db.models import Document, Job, Source
from sag_api.enums import JobStatus, JobType
from sag_api.parsing.mineru_artifacts import (
    assets_dir_for,
    iter_asset_image_references,
    legacy_asset_name,
    resolve_source_asset_image,
)
from sag_api.parsing.text import is_plain_text_path, normalize_newlines
from sag_api.services import source_version_files as files

if TYPE_CHECKING:
    from sag_api.sag import EngineManager


@dataclass(frozen=True, slots=True)
class DocumentImageArtifacts:
    markdown: str = ""
    published_parent: Path | None = None
    expected_assets_dir: str | None = None
    complete: bool = False
    origin: str = "none"
    native_markdown: bool = False


def _legacy_cache(raw: Path) -> tuple[Path | None, bool]:
    """Only the original, document-prefixed upload may own an unrecorded cache."""
    try:
        entries = os.listdir(long_path(raw.parent))
    except FileNotFoundError:
        return None, False
    stems = set()
    for name in entries:
        stem, suffix = os.path.splitext(name)
        if suffix in {".assets", ".md"} and stem.rpartition(".parsed.")[0] == raw.name:
            stems.add(stem)
    if len(stems) != 1:
        return None, bool(stems)
    return files._under(raw.parent, stems.pop() + ".md"), False


def _read_markdown(path: Path, digest: str | None) -> str | None:
    try:
        if resolved_path(path) != path:
            raise ValidationError("解析文件路径已重定向")
        before = files._stat(path)
        with long_path(path).open("rb") as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                raise ValidationError("解析文件已被替换")
            data = stream.read()
            after = os.fstat(stream.fileno())
            if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns or after.st_nlink != 1:
                raise ValidationError("读取期间解析文件内容已变化")
        if digest and hashlib.sha256(data).hexdigest() != digest:
            return None
        markdown = normalize_newlines(data.decode("utf-8-sig"))
        return markdown if markdown.strip() else None
    except (FileNotFoundError, UnicodeDecodeError):
        return None


def _legacy_assets(markdown: str, raw: Path, original: bool) -> str | None:
    """An old publication can authorize exactly one of its own sidecar names."""
    prefix = raw.name + ".parsed."
    old_prefix = legacy_asset_name(prefix)
    names = set()
    has_refs = False
    for reference in iter_asset_image_references(markdown, include_unrewritten=True):
        has_refs = True
        if not original or not reference.parts:
            continue
        name = reference.parts[0]
        if not name.startswith(prefix) and name.startswith(old_prefix):
            name = prefix + name[len(old_prefix):]
        if name.startswith(prefix) and name.rpartition(".parsed.")[0] == raw.name:
            names.add(name)
    if has_refs and len(names) != 1:
        raise ValidationError("无法确认旧文档图片归属")
    return names.pop() if names else None


def _request_field(*path: str):
    # Use a single JSON path. Nested extraction repeatedly copies large Markdown
    # bodies even when an image download needs only the publication identity.
    return Job.payload[("process_request", *path)].as_string()


def _matches_publication(
    checkpoint: dict | None, *, job_id: str, document_id: str, source_id: str,
    operation_id: str | None, publication_id: str | None, revision: int | None,
) -> bool:
    return (
        isinstance(checkpoint, dict)
        and type(checkpoint.get("version")) is int and checkpoint["version"] == 1
        and checkpoint.get("phase") in ("image_indexing", "completed")
        and checkpoint.get("job_id") == job_id
        and checkpoint.get("document_id") == document_id
        and checkpoint.get("source_id") == source_id
        and bool(operation_id) and checkpoint.get("operation_id") == operation_id
        and bool(publication_id) and checkpoint.get("publication_id") == publication_id
        and type(revision) is int and revision > 0
        and type(checkpoint.get("control_revision")) is int and checkpoint["control_revision"] == revision
    )


def image_checkpoint_matches(document: Document, job: Job) -> bool:
    """Check publication ownership. A newer candidate may have advanced the write revision."""
    if (
        not document.has_publication or job.type != JobType.PROCESS_DOCUMENT
        or job.document_id != document.id or job.source_id != document.source_id
    ):
        return False
    try:
        request = job.payload["process_request"]
        operation = request["context"]["operation_id"]
        article = request["source"]["descriptor"]["source_id"]
        revision = job.payload["control_revision"]
    except (KeyError, TypeError):
        return False
    return (
        operation == document.published_operation_id and article == document.sag_source_id
        and _matches_publication(
            job.image_checkpoint, job_id=job.id, document_id=document.id, source_id=document.source_id,
            operation_id=operation, publication_id=article, revision=revision,
        )
    )


async def _publication(
    session: AsyncSession, source: Source, publication: str | None, legacy_id: str | None,
) -> Row | None:
    owner = Document.sag_source_id == publication if publication is not None else Document.id == legacy_id
    revision = Job.payload["control_revision"]
    if session.get_bind().dialect.name == "sqlite":
        # SQLite JSON_EXTRACT maps true to 1. Only an actual integer can bind a revision.
        revision = case((func.json_type(Job.payload, "$.control_revision") == "integer", revision.as_integer()))
    query = (
        select(
            Document.id, Document.storage_path, Document.sag_source_id, Document.published_operation_id,
            Document.octx_installation_id, Document.octx_document_id,
            Job.id.label("job_id"), Job.source_id.label("job_source"), Job.type, Job.status,
            Job.image_checkpoint, revision.label("revision"),
            Job.payload["parsed_artifact", "path"].as_string().label("parsed"),
            _request_field("source", "original_file", "path").label("original"),
            _request_field("source", "descriptor", "data_source_id").label("config"),
            _request_field("source", "descriptor", "source_id").label("article"),
            _request_field("context", "request_digest").label("digest"),
        )
        .select_from(Document)
        .join(Source, Source.id == Document.source_id)
        .outerjoin(Job, and_(
            Job.document_id == Document.id,
            _request_field("context", "operation_id") == Document.published_operation_id,
        ))
        .where(
            Document.source_id == source.id, Source.sag_source_config_id == source.sag_source_config_id,
            Source.is_deleting.is_(False), Document.has_publication, owner,
        )
        .limit(2)
        .execution_options(autoflush=False)
    )
    rows = (await session.execute(query)).all()
    if len(rows) != 1:
        return None
    row = rows[0]
    if row.job_id is None:
        return row
    if row.type != JobType.PROCESS_DOCUMENT or row.original is not None and (
        not isinstance(row.original, str) or Path(row.original) != Path(row.storage_path)
    ):
        return None
    if row.status == JobStatus.SUCCEEDED and row.image_checkpoint is None:
        # Restored and legacy publications may only have an operation id and path.
        if (
            row.job_source not in (None, source.id) or row.config not in (None, source.sag_source_config_id)
            or row.article not in (None, row.sag_source_id)
        ):
            return None
    elif (
        row.job_source != source.id or row.config != source.sag_source_config_id
        or row.article != row.sag_source_id
        or not _matches_publication(
            row.image_checkpoint, job_id=row.job_id, document_id=row.id, source_id=source.id,
            operation_id=row.published_operation_id, publication_id=row.sag_source_id, revision=row.revision,
        )
    ):
        return None
    return row


async def _claimed_cache(session: AsyncSession, row: Row, cache: Path) -> bool:
    # A lone sibling is not legacy evidence if another job recorded it, e.g.
    # when the only parser output on disk belongs to a failed attempt.
    aliases = {cache, Path(os.path.abspath(row.storage_path)).with_name(cache.name)}
    paths = await session.scalars(
        select(Job.payload["parsed_artifact", "path"].as_string())
        .where(Job.document_id == row.id)
        .execution_options(autoflush=False)
    )
    return any(isinstance(path, str) and Path(os.path.abspath(path)) in aliases for path in paths)


async def _resolve(
    session: AsyncSession, engine_manager: EngineManager, source: Source, publication: str | None,
    *, upload_dir: str, document: Document | None = None, legacy_id: str | None = None,
) -> DocumentImageArtifacts:
    # An old in-memory Document must never select the new publication's files,
    # even when the filenames are identical.
    row = await _publication(session, source, publication, legacy_id)
    if row is None or document is not None and (
        document.id != row.id or document.source_id != source.id or document.storage_path != row.storage_path
        or document.published_operation_id != row.published_operation_id
    ):
        return DocumentImageArtifacts()

    root = files.source_upload_dir(source.id, upload_dir=upload_dir)
    raw, parsed = files.publication_file_paths(
        root, Path(os.path.abspath(upload_dir)) / storage_id(source.id), row.id, row.storage_path,
        row.parsed, row.octx_installation_id,
    )
    files._under(root, *raw.relative_to(root).parts)
    original = raw.parent == root and not row.octx_document_id
    if not publication and (not original or parsed and parsed.parent != root):
        return DocumentImageArtifacts()

    # Keep the frequent image HTTP path independent of Markdown size. A bound
    # path alone identifies the sidecar, including a restored bundle's child.
    assets = None
    native = (
        parsed == raw and raw.suffix.lower() in {".md", ".markdown"}
        and raw.parent != root and not row.octx_installation_id
    )
    plain_text = parsed == raw and is_plain_text_path(str(raw))
    if plain_text and document is None:
        return DocumentImageArtifacts()
    if parsed and not plain_text:
        if parsed.suffix.lower() not in {".md", ".markdown"}:
            return DocumentImageArtifacts()
        files._under(root, *parsed.relative_to(root).parts)
        assets = Path(assets_dir_for(str(parsed))).name
        if document is None:
            return DocumentImageArtifacts("", parsed.parent, assets, True, "parsed")
        markdown = await asyncio.to_thread(_read_markdown, parsed, row.digest)
        if markdown is not None:
            return DocumentImageArtifacts(markdown, parsed.parent, assets, True, "parsed", native)

    # Native jobs persist the exact Markdown sent to SAG. Snapshot and bundle
    # jobs can have just the operation id and a path, without a source body.
    if row.job_id:
        content = await session.scalar(
            select(_request_field("source", "content")).where(
                Job.id == row.job_id, Job.document_id == row.id,
                _request_field("context", "operation_id") == row.published_operation_id,
            ).execution_options(autoflush=False)
        )
        if isinstance(content, str) and content.strip():
            # An unconverted text upload can prove zero images from its bound
            # request, but cannot authorize any sidecar in the upload directory.
            if plain_text and any(iter_asset_image_references(content, include_unrewritten=True)):
                return DocumentImageArtifacts()
            if not parsed:
                assets = _legacy_assets(content, raw, original)
            return DocumentImageArtifacts(content, (parsed or raw).parent, assets, True, "operation", native)

    if plain_text or row.image_checkpoint is not None:
        # Truncated engine output cannot prove a complete scan of a new publication.
        return DocumentImageArtifacts()

    ambiguous = False
    cache = None
    if not parsed and original:
        cache, ambiguous = await asyncio.to_thread(_legacy_cache, raw)
        if cache:
            if await _claimed_cache(session, row, cache):
                return DocumentImageArtifacts()
            markdown = await asyncio.to_thread(_read_markdown, cache, row.digest)
            if markdown is not None:
                return DocumentImageArtifacts(markdown, cache.parent, cache.with_suffix(".assets").name, True, "legacy")

    # Published SAG text can lose references at chunk boundaries. Positive
    # matches help repair an index, but cannot authorize deleting other rows.
    markdown = await engine_manager.get_document_markdown(
        source.sag_source_config_id, row.sag_source_id, source=source,
    )
    if not markdown or not markdown.strip():
        return DocumentImageArtifacts()
    if parsed and assets:
        parent = parsed.parent
        has_refs = any(iter_asset_image_references(markdown, include_unrewritten=True))
        complete = not has_refs and not long_path(parent / assets / "images").exists()
    else:
        parent = raw.parent
        assets = _legacy_assets(markdown, raw, original)
        complete = not assets and not ambiguous and not cache
    return DocumentImageArtifacts(markdown, parent, assets, complete, "published")


async def resolve_document_image_artifacts(
    session: AsyncSession, engine_manager: EngineManager, source: Source, document: Document, *, upload_dir: str,
) -> DocumentImageArtifacts:
    """Resolve a committed input. An incomplete result must never trigger a full replacement."""
    try:
        return await _resolve(
            session, engine_manager, source, document.sag_source_id, upload_dir=upload_dir, document=document,
        )
    except (ValidationError, ValueError, OSError):
        return DocumentImageArtifacts()


async def published_image_assets(
    session: AsyncSession, source: Source, publication: str | None, *,
    upload_dir: str, engine_manager: EngineManager, legacy_id: str | None = None,
) -> DocumentImageArtifacts:
    """Resolve the sidecar once per publication without reading the usual parsed Markdown."""
    try:
        return await _resolve(
            session, engine_manager, source, publication, upload_dir=upload_dir, legacy_id=legacy_id,
        )
    except (ValidationError, ValueError, OSError):
        return DocumentImageArtifacts()


def resolve_published_asset_path(
    artifacts: DocumentImageArtifacts, source: Source, assets_dir: str, image_path: str, *, upload_dir: str,
) -> str | None:
    """Check each file even when several hits share the same verified directory."""
    expected = artifacts.expected_assets_dir
    if not expected or assets_dir not in (expected, legacy_asset_name(expected)):
        return None
    return resolve_source_asset_image(
        upload_dir, source.id, expected, image_path, published_parent=artifacts.published_parent,
    )


async def published_asset_image(
    session: AsyncSession, source: Source, publication: str | None, assets_dir: str, image_path: str,
    *, upload_dir: str, engine_manager: EngineManager,
) -> str | None:
    """Only serve the same publication and sidecar that the indexer can use."""
    artifacts = await published_image_assets(
        session, source, publication, upload_dir=upload_dir,
        engine_manager=engine_manager, legacy_id=assets_dir.partition("_")[0],
    )
    return resolve_published_asset_path(artifacts, source, assets_dir, image_path, upload_dir=upload_dir)
