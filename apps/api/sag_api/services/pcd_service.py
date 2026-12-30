"""Publish and query a PCD index independently of semantic retrieval."""

from __future__ import annotations

import asyncio
import hashlib
from io import BytesIO

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import settings
from sag_api.core.errors import ConflictError, NotFoundError, ValidationError
from sag_api.core.paths import long_path
from sag_api.db.models import Document, Job, Source
from sag_api.db.models.pcd import PcdCondition, PcdIndex, PcdReference
from sag_api.parsing.pcd import Sheet, extract_sheet, identifier, microns, page_image
from sag_api.schemas.pcd import (
    PcdHit,
    PcdIndexRequest,
    PcdIndexResponse,
    PcdIssue,
    PcdLayer,
    PcdSearchRequest,
    PcdSearchResponse,
)
from sag_api.services.document_image_artifacts import publication_artifacts, read_publication_markdown
from sag_api.services.source_version_files import publication_file_paths


def _read_sheet(
    document: Document, path: str, parsed: str | None, digest: str | None, markdown_digest: str | None
) -> Sheet | None:
    try:
        _, raw, text = publication_file_paths(settings.upload_dir, document.source_id, document.id, path, parsed, None)
        # Bound the work on unrelated PDFs. Scanned PCDs need the leading
        # MinerU table and a verified binding to the published Markdown.
        markdown = ""
        if text and text != raw and text.suffix.lower() in {".md", ".markdown"}:
            try:
                if long_path(text).stat().st_size <= 512 * 1024:
                    markdown = read_publication_markdown(text, markdown_digest) or ""
            except OSError:
                pass
        return extract_sheet(str(raw), document.filename, markdown, digest)
    except (OSError, ValidationError, ValueError):
        return Sheet("", incomplete=True) if identifier(document.filename).startswith("PCD-") else None


async def prepare_pcd_index(document: Document, job: Job) -> Sheet | None:
    """Perform PDF I/O outside the publication write transaction."""
    if document.octx_installation_id or not document.filename.lower().endswith(".pdf"):
        return None
    payload = job.payload or {}
    path = (payload.get("input_artifact") or {}).get("path") or document.storage_path
    parsed = (payload.get("parsed_artifact") or {}).get("path")
    digest = (payload.get("processing_identity") or {}).get("original_sha256")

    context = (payload.get("process_request") or {}).get("context") or {}
    return await asyncio.to_thread(_read_sheet, document, path, parsed, digest, context.get("request_digest"))


async def replace_pcd_index(session: AsyncSession, source: Source, document: Document, sheet: Sheet) -> None:
    """Called only after the publication barrier succeeds, in the same transaction."""
    await session.execute(delete(PcdIndex).where(PcdIndex.document_id == document.id))
    number, _, revision = sheet.code.rpartition("-")
    index = PcdIndex(
        document_id=document.id,
        source_id=source.id,
        config_id=source.sag_source_config_id,
        input_id=document.sag_source_id,
        operation_id=document.published_operation_id,
        sha256=sheet.sha256,
        method=sheet.method,
        incomplete=sheet.incomplete,
        rejected_rows=sheet.rejected_rows,
        simulated=sheet.simulated,
        code=sheet.code,
        number=number,
        revision=revision,
        revision_state=sheet.revision_state,
        fastener=sheet.fastener,
        device=sheet.device,
    )

    session.add(index)
    await session.flush()
    for row in sheet.rows:
        first, last = row.layers[0], row.layers[-1]
        middle = row.layers[1] if len(row.layers) == 3 else None
        session.add(
            PcdCondition(
                index_id=index.id,
                row_no=row.row_no,
                raw=row.raw,
                bbox=row.bbox,
                entry=first.material,
                entry_um=first.um,
                exit=last.material,
                exit_um=last.um,
                middle=middle.material if middle else None,
                middle_um=middle.um if middle else None,
                total_um=row.total_um,
                outside_range=row.outside_range,
            )
        )
    for item, value in sheet.references | {("", drawing) for drawing in sheet.drawings}:
        session.add(PcdReference(index_id=index.id, identifier=value, item=item))
    await session.flush()


async def index_pcd_batch(session: AsyncSession, request: PcdIndexRequest) -> PcdIndexResponse:
    """Rebuild a bounded batch from existing publications without reprocessing the source."""
    source = await session.get(Source, request.source_id)
    if not source or source.is_deleting:
        raise NotFoundError("所选信源不可用")
    batch_size = 10
    statement = select(Document).where(
        Document.source_id == source.id,
        Document.has_publication,
        Document.octx_installation_id.is_(None),
        func.lower(Document.filename).endswith(".pdf"),
        Document.id > (request.after_id or ""),
    )
    documents = list(await session.scalars(statement.order_by(Document.id).limit(batch_size + 1)))
    batch = documents[:batch_size]
    inputs = []
    for doc in batch:
        row = await publication_artifacts(session, source, None, doc.id)
        if (
            not row
            or row.sag_source_id != doc.sag_source_id
            or row.published_operation_id != doc.published_operation_id
        ):
            raise ConflictError("无法确认已发布的文档，请重新建库")
        inputs.append((doc, row.storage_path, row.parsed, row.original_sha256, row.digest))
    known = _published(PcdIndex.document_id, scope=_source_scope([source.id], include_hidden=True))
    indexed = set(await session.scalars(known.where(PcdIndex.document_id.in_([doc.id for doc in batch]))))
    await session.commit()

    sheets = []
    for args in inputs:
        doc = args[0]
        sheet = await asyncio.to_thread(_read_sheet, *args)
        # A renamed PDF can lose its only PCD identifier when the published
        # Markdown no longer verifies. Retire its old rows, but skip ordinary PDFs.
        if sheet is None and doc.id in indexed:
            sheet = Sheet("", incomplete=True)
        if sheet is not None:
            sheets.append((doc, sheet))
    for doc, sheet in sheets:
        # Acquire the SQLite writer / PostgreSQL row lock only after PDF I/O.
        # Keep the document timestamp and the publication itself unchanged.
        locked = await session.execute(
            update(Document)
            .where(
                Document.id == doc.id,
                Document.has_publication,
                Document.storage_path == doc.storage_path,
                Document.sag_source_id == doc.sag_source_id,
                Document.published_operation_id == doc.published_operation_id,
                Document.source_id.in_(
                    select(Source.id).where(
                        Source.id == source.id,
                        Source.sag_source_config_id == source.sag_source_config_id,
                        Source.is_deleting.is_(False),
                    )
                ),
            )
            .values(updated_at=Document.updated_at)
            .execution_options(synchronize_session=False)
        )
        if locked.rowcount != 1:
            raise ConflictError("文档已更新，请重新建库")
        await replace_pcd_index(session, source, doc, sheet)
    await session.commit()
    return PcdIndexResponse(
        scanned=len(batch),
        indexed=sum(bool(s.rows) for _, s in sheets),
        incomplete=sum(s.incomplete for _, s in sheets),
        next_id=batch[-1].id if len(documents) > len(batch) else None,
    )


def _source_scope(source_ids: list[str] | None, *, include_hidden: bool = False):
    clause = Source.is_deleting.is_(False)
    if source_ids is not None:
        clause &= Source.id.in_(source_ids)
    if source_ids is None or not include_hidden:
        clause &= Source.hidden.is_(False)
    return clause


def _published(*columns, scope):
    return (
        select(*columns)
        .select_from(PcdIndex)
        .join(Document, Document.id == PcdIndex.document_id)
        .join(Source, Source.id == Document.source_id)
        .where(
            Document.has_publication,
            Document.octx_installation_id.is_(None),
            scope,
            PcdIndex.source_id == Source.id,
            PcdIndex.config_id == Source.sag_source_config_id,
            PcdIndex.input_id == Document.sag_source_id,
            PcdIndex.operation_id.is_not_distinct_from(Document.published_operation_id),
        )
    )


async def visible_pcd_sources(session: AsyncSession) -> list[Source]:
    """Exact SQL lookup needs no semantic candidate limit or per-source engine fan-out."""
    ids = _published(PcdIndex.source_id, scope=_source_scope(None))
    return list(await session.scalars(select(Source).where(Source.id.in_(ids)).order_by(Source.id)))


def _reference(*clauses):
    return select(PcdReference.index_id).where(PcdReference.index_id == PcdIndex.id, *clauses).exists()


def _predicates(query: PcdSearchRequest):
    if key := query.identifier:
        yield or_(
            PcdIndex.number == key,
            PcdIndex.code == key,
            PcdIndex.fastener == key,
            PcdIndex.device == key,
            PcdCondition.entry == key,
            PcdCondition.middle == key,
            PcdCondition.exit == key,
            _reference(
                PcdReference.identifier == key,
                or_(PcdReference.item == "", PcdReference.item == query.item) if query.item else True,
            ),
        )
    for name in ("fastener", "device", "revision"):
        if value := getattr(query, name):
            yield getattr(PcdIndex, name) == value
    if query.revision_mode != "all":
        yield PcdIndex.revision_state == query.revision_mode
    if query.row_no is not None:
        yield PcdCondition.row_no == query.row_no
    if query.drawing:
        yield _reference(PcdReference.item == "", PcdReference.identifier == query.drawing)
    if query.ref or query.item:
        # The name and standard must belong to the same printed control.
        yield _reference(
            PcdReference.item == query.item if query.item else PcdReference.item != "",
            PcdReference.identifier == query.ref if query.ref else True,
        )
    if query.layer_count:
        yield PcdCondition.middle.is_(None) if query.layer_count == 2 else PcdCondition.middle.is_not(None)
    for side in ("entry", "middle", "exit"):
        if material := getattr(query, side):
            yield getattr(PcdCondition, side) == material
    for name in ("entry", "middle", "exit", "total"):
        if value := getattr(query, f"{name}_mm"):
            yield getattr(PcdCondition, f"{name}_um") == microns(value)


def _mm(um: int) -> str:
    return f"{um // 1000}.{um % 1000:03d}".rstrip("0").rstrip(".")


def _hit(index: PcdIndex, row: PcdCondition, filename: str, source: str, refs: list[PcdReference]) -> PcdHit:
    references = {r.item: r.identifier for r in refs if r.item}
    if len(references) != sum(bool(r.item) for r in refs):
        # Earlier indexes could contain two identifiers for the same control.
        raise ConflictError(f"《{filename}》同一控制项存在不同引用号，请补建 PCD 索引后复核。")
    return PcdHit(
        index_id=index.id,
        source_id=index.source_id,
        source_name=source,
        document_id=index.document_id,
        filename=filename,
        code=index.code,
        revision=index.revision,
        revision_state=index.revision_state,
        simulated=index.simulated,
        method=index.method,
        outside_range=row.outside_range,
        fastener=index.fastener,
        device=index.device,
        drawings=sorted(r.identifier for r in refs if not r.item),
        references=references,
        layers=[
            PcdLayer(side=side, material=material, thickness_mm=_mm(getattr(row, f"{side}_um")))
            for side in ("entry", "middle", "exit")
            if (material := getattr(row, side))
        ],
        total_mm=_mm(row.total_um),
        row_no=row.row_no,
        raw=row.raw,
        bbox=row.bbox,
    )


async def search_pcd(
    session: AsyncSession, query: PcdSearchRequest, *, include_hidden: bool = False
) -> PcdSearchResponse:
    scope = _source_scope(query.source_ids, include_hidden=include_hidden)
    if query.source_ids is not None:
        available = await session.scalar(select(func.count()).select_from(Source).where(scope))
        if available != len(set(query.source_ids)):
            raise NotFoundError("所选信息源已不可用，请重新选择")
    # Unlike top-k search, count the entire qualified scope before pagination.
    indexed, incomplete = (
        await session.execute(
            _published(
                func.count().filter(PcdIndex.method != "unreadable"),
                func.count().filter(PcdIndex.incomplete),
                scope=scope,
            )
        )
    ).one()
    issues = []
    if incomplete:
        review = (
            _published(Source.name, Document.filename, PcdIndex.rejected_rows, scope=scope)
            .where(PcdIndex.incomplete)
            .order_by(Source.name, Document.filename, Document.id)
            .limit(10)
        )
        issues = [
            PcdIssue(source_name=name, filename=filename, rejected_rows=rows)
            for name, filename, rows in await session.execute(review)
        ]
    match = (
        _published(PcdIndex, PcdCondition, Document.filename, Source.name, scope=scope)
        .join(PcdCondition, PcdCondition.index_id == PcdIndex.id)
        .where(*_predicates(query))
    )
    documents, count = (
        await session.execute(
            match.with_only_columns(
                func.count(func.distinct(PcdIndex.id)),
                func.count(),
            )
        )
    ).one()
    results = (
        await session.execute(
            match.order_by(PcdIndex.code, PcdIndex.document_id, PcdCondition.row_no)
            .offset(query.offset)
            .limit(query.page_size)
        )
    ).all()
    refs: dict[str, list[PcdReference]] = {r.id: [] for r, *_ in results}
    if refs:
        for ref in await session.scalars(
            select(PcdReference).where(PcdReference.index_id.in_(list(refs))).order_by(PcdReference.item)
        ):
            refs[ref.index_id].append(ref)
        # A publication can change while the references are loaded.
        valid = await session.scalars(_published(PcdIndex.id, scope=scope).where(PcdIndex.id.in_(list(refs))))
        if set(valid) != refs.keys():
            raise ConflictError("PCD 已更新，请重新查询")
    hits = [_hit(*result, refs[result[0].id]) for result in results]
    end = query.offset + len(hits)
    return PcdSearchResponse(
        indexed_documents=indexed,
        incomplete_documents=incomplete,
        issues=issues,
        document_count=documents,
        row_count=count,
        hits=hits,
        next_offset=end if hits and end < count else None,
    )


def _first_page(
    source_id: str, document_id: str, path: str, digest: str, bbox: list[float] | None = None,
) -> bytes:
    import pdfplumber
    from PIL import ImageDraw

    _, raw, _ = publication_file_paths(settings.upload_dir, source_id, document_id, path, None, None)
    with long_path(raw).open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ConflictError("PCD 原件已变更，请重新建库")
        stream.seek(0)
        with pdfplumber.open(stream, pages=[1]) as pdf:
            image = page_image(pdf.pages[0])
            if bbox:
                left, top, right, bottom = bbox
                image = image.convert("RGB")
                ImageDraw.Draw(image, "RGBA").rectangle(
                    (left * image.width, top * image.height, right * image.width, bottom * image.height),
                    fill=(252, 211, 77, 72), outline=(245, 158, 11, 220), width=3,
                )
            buffer = BytesIO()
            image.save(buffer, format="PNG")
            return buffer.getvalue()


async def pcd_page(
    session: AsyncSession, source_id: str, index_id: str, *, row_no: int | None = None, include_hidden: bool = False,
) -> bytes:
    scope = _source_scope([source_id], include_hidden=include_hidden)
    query = _published(Document.id, Document.storage_path, PcdIndex.sha256, scope=scope).where(
        PcdIndex.id == index_id, PcdIndex.method != "unreadable"
    )
    if row_no is not None:
        query = (
            query.join(PcdCondition, PcdCondition.index_id == PcdIndex.id)
            .where(PcdCondition.row_no == row_no)
            .add_columns(PcdCondition.bbox)
        )
    record = (await session.execute(query)).one_or_none()
    if not record:
        raise NotFoundError("PCD 原件不可用")
    await session.commit()
    try:
        image = await asyncio.to_thread(_first_page, source_id, *record)
    except (OSError, ValidationError) as error:
        raise NotFoundError("PCD 原件不可用") from error
    if (await session.execute(query)).one_or_none() != record:
        raise ConflictError("PCD 已更新，请重新查询")
    return image
