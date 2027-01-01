"""Publish and query a PCD index independently of semantic retrieval."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from io import BytesIO
from typing import TYPE_CHECKING, Literal
from weakref import WeakValueDictionary

from sqlalchemy import case, delete, func, or_, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from sag_api.core.config import settings
from sag_api.core.error_taxonomy import ErrorCode
from sag_api.core.errors import ConflictError, NotFoundError, ValidationError
from sag_api.core.logging import get_logger
from sag_api.core.paths import long_path
from sag_api.db.models import Document, Job, Source
from sag_api.db.models.pcd import PcdCondition, PcdIndex, PcdIndexProgress, PcdReference
from sag_api.parsing.document_paths import is_parsed_only
from sag_api.parsing.mineru_artifacts import rewrite_api_image_links
from sag_api.parsing.pcd import Sheet, extract_sheet, identifier, microns, page_image
from sag_api.schemas.pcd import (
    PcdDocumentHit,
    PcdHit,
    PcdIndexRequest,
    PcdIndexResponse,
    PcdIssue,
    PcdLayer,
    PcdRow,
    PcdSearchRequest,
    PcdSearchResponse,
    PcdValueHit,
)
from sag_api.services.document_image_artifacts import publication_artifacts, read_publication_markdown
from sag_api.services.source_version_files import publication_file_paths

if TYPE_CHECKING:
    from sag_api.sag import EngineManager

log = get_logger("services.pcd")
_build_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()


def _read_sheet(
    document: Document, path: str, parsed: str | None, digest: str | None, markdown_digest: str | None
) -> Sheet | None:
    stage = "publication_paths"
    try:
        _, raw, text = publication_file_paths(settings.upload_dir, document.source_id, document.id, path, parsed, None)
        # Bound the work on unrelated PDFs. Scanned PCDs need the leading
        # MinerU table and a verified binding to the published Markdown.
        markdown = ""
        if text and text != raw and text.suffix.lower() in {".md", ".markdown"}:
            stage = "read_markdown"
            for attempt in (1, 2):
                try:
                    if long_path(text).stat().st_size <= 512 * 1024:
                        markdown = read_publication_markdown(text, markdown_digest) or ""
                    break
                except FileNotFoundError:
                    break  # Text PDFs can be independently verified against the original.
                except OSError as error:
                    if attempt == 2:
                        raise
                    log.warning(
                        "PCD 将重试 document_id=%s stage=%s reason=%s retryable=True",
                        document.id, stage, type(error).__name__,
                    )
        stage = "read_pdf"
        return extract_sheet(str(raw), document.filename, markdown, digest)
    except (OSError, ValidationError, ValueError) as error:
        log.warning(
            "PCD 未通过校验 document_id=%s stage=%s reason=%s retryable=%s",
            document.id, stage, type(error).__name__, isinstance(error, OSError),
        )
        return Sheet("", incomplete=True) if identifier(document.filename).startswith("PCD-") else None


async def prepare_pcd_index(document: Document, job: Job) -> Sheet | None:
    """Perform PDF I/O outside the publication write transaction."""
    if is_parsed_only(document) or not document.filename.lower().endswith(".pdf"):
        return None
    payload = job.payload or {}
    path = (payload.get("input_artifact") or {}).get("path") or document.storage_path
    parsed = (payload.get("parsed_artifact") or {}).get("path")
    digest = (payload.get("processing_identity") or {}).get("original_sha256")

    context = (payload.get("process_request") or {}).get("context") or {}
    return await asyncio.to_thread(_read_sheet, document, path, parsed, digest, context.get("request_digest"))


async def replace_pcd_index(session: AsyncSession, source: Source, document: Document, sheet: Sheet) -> str:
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
    return index.id


async def index_pcd_batch(session: AsyncSession, request: PcdIndexRequest) -> PcdIndexResponse:
    """Rebuild a bounded batch from existing publications without reprocessing the source."""
    if not request.build_id:
        return await _index_batch(session, request)
    # If the client timed out while this worker was still reading PDFs, wait
    # for its commit before checking progress. The database owns the receipts.
    lock = _build_locks.setdefault((request.source_id, request.build_id), asyncio.Lock())
    async with lock:
        return await _index_batch(session, request)


def _published_pdf():
    # A package can retain the original PDF's display name even when it
    # contains only a Markdown snapshot. Keep this in sync with is_parsed_only.
    return (
        Document.has_publication
        & Document.octx_installation_id.is_(None)
        & func.lower(Document.filename).endswith(".pdf")
        & or_(Document.octx_document_id.is_(None), func.lower(Document.storage_path).endswith(".pdf"))
    )


async def _index_batch(session: AsyncSession, request: PcdIndexRequest) -> PcdIndexResponse:
    source = await session.get(Source, request.source_id)
    if not source or source.is_deleting:
        raise NotFoundError("所选信源不可用")
    batch_size = 10
    statement = select(Document).where(
        Document.source_id == source.id,
        _published_pdf(),
        Document.id > (request.after_id or ""),
    )
    documents = list(await session.scalars(statement.order_by(Document.id).limit(batch_size + 1)))
    batch = documents[:batch_size]
    ids = [doc.id for doc in batch]
    known = _published(
        PcdIndex.document_id, PcdIndex.id, PcdIndex.method, PcdIndex.incomplete,
        scope=_source_scope([source.id], include_hidden=True),
    ).where(PcdIndex.document_id.in_(ids))
    indexed = {row.document_id: row for row in await session.execute(known)}
    progress = {}
    if request.build_id:
        saved = select(PcdIndexProgress).where(PcdIndexProgress.document_id.in_(ids))
        progress = {row.document_id: row for row in await session.scalars(saved)}
    indexed_count = incomplete_count = 0
    inputs = []
    for doc in batch:
        row = await publication_artifacts(session, source, None, doc.id)
        if (
            not row
            or row.sag_source_id != doc.sag_source_id
            or row.published_operation_id != doc.published_operation_id
        ):
            raise ConflictError("无法确认已发布的文档，请重新建库")
        artifacts = (row.storage_path, row.parsed, row.original_sha256, row.digest)
        build_key = None
        if request.build_id:
            identity = (
                request.build_id, source.id, source.sag_source_config_id, doc.id, doc.filename,
                doc.sag_source_id, doc.published_operation_id, *artifacts,
            )
            build_key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            prior = progress.get(doc.id)
            current = indexed.get(doc.id)
            if prior and prior.build_key == build_key and prior.index_id == (current.id if current else None):
                if not current:
                    continue  # This published PDF was already checked and is not a PCD.
                if current.method != "unreadable":
                    indexed_count += 1
                    incomplete_count += current.incomplete
                    continue
        inputs.append((doc, artifacts, build_key))
    await session.commit()

    sheets = []
    for doc, artifacts, build_key in inputs:
        sheet = await asyncio.to_thread(_read_sheet, doc, *artifacts)
        # A renamed PDF can lose its only PCD identifier when the published
        # Markdown no longer verifies. Retire its old rows, but skip ordinary PDFs.
        if sheet is None and doc.id in indexed:
            sheet = Sheet("", incomplete=True)
        if sheet is not None or build_key:
            sheets.append((doc, sheet, build_key))
    for doc, sheet, build_key in sheets:
        # Acquire the SQLite writer / PostgreSQL row lock only after PDF I/O.
        # Keep the document timestamp and the publication itself unchanged.
        locked = await session.execute(
            update(Document)
            .where(
                Document.id == doc.id,
                _published_pdf(),
                Document.filename == doc.filename,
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
        index_id = None
        if sheet is not None:
            indexed_count += bool(sheet.rows)
            incomplete_count += sheet.incomplete
            if sheet.method == "unreadable" and doc.id in indexed:
                # Keep the previously validated rows until a successful retry.
                # Hide them, including old preview links, while unverified.
                await session.execute(
                    update(PcdIndex).where(PcdIndex.id == indexed[doc.id].id)
                    .values(method="unreadable", incomplete=True, rejected_rows=sheet.rejected_rows)
                )
                continue
            index_id = await replace_pcd_index(session, source, doc, sheet)
        if build_key:
            await session.execute(delete(PcdIndexProgress).where(PcdIndexProgress.document_id == doc.id))
            session.add(PcdIndexProgress(document_id=doc.id, build_key=build_key, index_id=index_id))
    await session.commit()
    return PcdIndexResponse(
        scanned=len(batch),
        indexed=indexed_count,
        incomplete=incomplete_count,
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
            _published_pdf(),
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


def _origin(index: PcdIndex, filename: str, source: str) -> dict:
    return dict(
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
    )


def _location(row: PcdCondition) -> dict:
    return dict(row_no=row.row_no, raw=row.raw, bbox=row.bbox, outside_range=row.outside_range)


def _row(row: PcdCondition) -> PcdRow:
    return PcdRow(
        **_location(row),
        layers=[
            PcdLayer(side=side, material=material, thickness_mm=_mm(getattr(row, f"{side}_um")))
            for side in ("entry", "middle", "exit")
            if (material := getattr(row, side))
        ],
        total_mm=_mm(row.total_um),
    )


def _parameter_rows(match, query: PcdSearchRequest):
    """One occurrence per (value, published index, physical row), even for repeated layers or references."""
    field = query.group_by
    keys = (PcdIndex.id.label("index_id"), PcdCondition.row_no)
    if field in ("material", "thickness_mm"):
        suffix = "_um" if field == "thickness_mm" else ""
        columns = [getattr(PcdCondition, side + suffix) for side in ("entry", "middle", "exit")]
        return union(*(
            match.with_only_columns(*keys, column.label("value")).where(column.is_not(None))
            for column in columns
        ))
    if field in ("drawing", "item", "ref"):
        # Keep the filter's correlated EXISTS independent of the projected control.
        ref = aliased(PcdReference)
        match = match.join(ref, ref.index_id == PcdIndex.id)
        if field == "drawing":
            match = match.where(ref.item == "")
            if query.drawing:
                match = match.where(ref.identifier == query.drawing)
        else:
            match = match.where(ref.item != "")
            if query.item:
                match = match.where(ref.item == query.item)
            if query.ref:
                match = match.where(ref.identifier == query.ref)
            elif query.identifier and field == "item":
                # A generic identifier can also be a standard number. When
                # that is the match, only return controls citing that number.
                match = match.where(or_(
                    ref.identifier == query.identifier,
                    ~_reference(PcdReference.item != "", PcdReference.identifier == query.identifier),
                ))
        column = ref.item if field == "item" else ref.identifier
        return match.with_only_columns(*keys, column.label("value")).distinct()
    if field == "layer_count":
        column = case((PcdCondition.middle.is_(None), 2), else_=3)
    elif field in ("device", "fastener", "revision"):
        column = getattr(PcdIndex, field)
        match = match.where(column != "")
    else:
        column = getattr(PcdCondition, field.replace("_mm", "_um"))
    return match.with_only_columns(*keys, column.label("value")).where(column.is_not(None))


async def _parameter_page(session: AsyncSession, match, query: PcdSearchRequest):
    if query.group_by in ("item", "ref"):
        # Legacy indexes can contain ambiguous references. Check the full
        # control before a ref filter or DISTINCT masks the conflict.
        conflict = await session.scalar(
            select(PcdReference.index_id)
            .where(PcdReference.item != "", PcdReference.index_id.in_(match.with_only_columns(PcdIndex.id)))
            .group_by(PcdReference.index_id, PcdReference.item).having(func.count() > 1).limit(1)
        )
        if conflict:
            raise ConflictError(
                "同一控制项存在不同引用号，请补建 PCD 索引后复核。", code=ErrorCode.PCD_INDEX_REVIEW_REQUIRED
            )
    def ordered(column):
        # Keep page boundaries stable when the server locale sorts punctuation
        # or mixed Chinese and Latin material names differently from SQLite.
        if (
            session.get_bind().dialect.name == "postgresql"
            and query.group_by != "layer_count" and not query.group_by.endswith("_mm")
        ):
            return column.collate("C")
        return column

    # Rank once per value to choose the row with the lowest (index_id, row_no).
    # A correlated lookup can repeat the full occurrence scan per hit.
    values = _parameter_rows(match, query).subquery().c
    ranked = select(
        values.value, values.index_id, values.row_no,
        func.row_number().over(
            partition_by=values.value, order_by=(values.index_id, values.row_no),
        ).label("position_in_group"),
    ).subquery().c
    page = (
        select(
            ranked.value, func.count(func.distinct(ranked.index_id)).label("docs"),
            func.count().label("rows"), func.count().over().label("total"),
            func.min(ranked.index_id).label("sample_id"),
            func.min(case((ranked.position_in_group == 1, ranked.row_no))).label("sample_row"),
        )
        .group_by(ranked.value).order_by(ordered(ranked.value)).offset(query.offset).limit(query.page_size)
        .subquery()
    )
    statement = (
        match.join(page, page.c.sample_id == PcdIndex.id)
        .where(PcdCondition.row_no == page.c.sample_row)
        .add_columns(page.c.value, page.c.docs, page.c.rows, page.c.total)
        .order_by(ordered(page.c.value))
    )
    results = (await session.execute(statement)).all()
    total = results[0][-1] if results else 0
    if not results and query.offset:
        # An offset past the end still needs the exact number of distinct values.
        total = await session.scalar(select(func.count(func.distinct(values.value))))
    hits = [
        PcdValueHit(
            **_origin(index, filename, source), **_location(row),
            value=_mm(value) if query.group_by.endswith("_mm") else str(value),
            document_count=docs, row_count=rows,
        )
        for index, row, filename, source, value, docs, rows, _ in results
    ]
    return total, hits


async def _file_page(session: AsyncSession, match, query: PcdSearchRequest):
    order = (PcdIndex.code, PcdIndex.document_id)
    if query.group_by == "document":
        # Page unique publications before loading their rows. Equal codes in
        # different documents or sources must not collapse into one result.
        page = (
            match.with_only_columns(PcdIndex.id, *order).distinct().order_by(*order)
            .offset(query.offset).limit(query.page_size).subquery()
        )
        statement = match.join(page, page.c.id == PcdIndex.id).order_by(*order, PcdCondition.row_no)
    else:
        statement = match.order_by(*order, PcdCondition.row_no).offset(query.offset).limit(query.page_size)
    results = (await session.execute(statement)).all()
    refs: dict[str, list[PcdReference]] = {r.id: [] for r, *_ in results}
    if not refs:
        return []
    for ref in await session.scalars(
        select(PcdReference).where(PcdReference.index_id.in_(list(refs))).order_by(PcdReference.item)
    ):
        refs[ref.index_id].append(ref)
    hits = []
    for index, row, filename, source in results:
        if query.group_by == "document" and hits and hits[-1].index_id == index.id:
            hits[-1].rows.append(_row(row))
            continue
        items = refs[index.id]
        references = {r.item: r.identifier for r in items if r.item}
        if len(references) != sum(bool(r.item) for r in items):
            raise ConflictError(
                f"《{filename}》同一控制项存在不同引用号，请补建 PCD 索引后复核。",
                code=ErrorCode.PCD_INDEX_REVIEW_REQUIRED,
            )
        file = dict(
            **_origin(index, filename, source), fastener=index.fastener, device=index.device,
            drawings=sorted(r.identifier for r in items if not r.item), references=references,
        )
        if query.group_by == "document":
            hits.append(PcdDocumentHit(**file, rows=[_row(row)]))
        else:
            hits.append(PcdHit(**file, **_row(row).model_dump()))
    return hits


async def search_pcd(
    session: AsyncSession, query: PcdSearchRequest, *, include_hidden: bool = False
) -> PcdSearchResponse:
    scope = _source_scope(query.source_ids, include_hidden=include_hidden)
    if query.source_ids is not None:
        available = await session.scalar(select(func.count()).select_from(Source).where(scope))
        if available != len(set(query.source_ids)):
            raise NotFoundError("所选信息源已不可用，请重新选择")
    if session.get_bind().dialect.name == "sqlite":
        # Legacy sqlite3 does not BEGIN for SELECT. A savepoint pins one read
        # snapshot across counts and pages without committing the caller's work.
        async with session.begin_nested():
            indexed, incomplete = (
                await session.execute(
                    _published(
                        func.count(case((PcdIndex.method != "unreadable", 1))),
                        func.count(case((PcdIndex.incomplete, 1))),
                        scope=scope,
                    )
                )
            ).one()
            result = await _read_search(session, query, scope, indexed=indexed, incomplete=incomplete)

        # Recheck the actual page after reading references and leaving the snapshot.
        page_ids = {hit.index_id for hit in result.hits}
        if not page_ids:
            return result
        valid = await session.scalars(
            _published(PcdIndex.id, scope=scope).where(PcdIndex.id.in_(page_ids), PcdIndex.method != "unreadable")
        )
        changed = set(valid) != page_ids
    else:
        # Under READ COMMITTED even a savepoint can see a new publication.
        # Replacements get new IDs. A failed validation can hide one in place.
        # GROUP_CONCAT may truncate the inventory, hiding a concurrent change
        # beyond the prefix. Use the same inventory for counts and page validation.
        inventory = _published(PcdIndex.id, PcdIndex.method, PcdIndex.incomplete, scope=scope)
        before = set(await session.execute(inventory))
        valid_ids = {row.id for row in before if row.method != "unreadable"}
        result = await _read_search(
            session, query, scope, indexed=len(valid_ids), incomplete=sum(bool(row.incomplete) for row in before),
        )
        changed = set(await session.execute(inventory)) != before or any(
            hit.index_id not in valid_ids for hit in result.hits
        )

    if changed:
        raise ConflictError("PCD 已更新，请重新查询", code=ErrorCode.PCD_PUBLICATION_CHANGED, retryable=True)
    return result


async def _read_search(
    session: AsyncSession, query: PcdSearchRequest, scope, *, indexed: int, incomplete: int
) -> PcdSearchResponse:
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
        .where(PcdIndex.method != "unreadable", *_predicates(query))
    )
    documents, count = (
        await session.execute(
            match.with_only_columns(
                func.count(func.distinct(PcdIndex.id)),
                func.count(),
            )
        )
    ).one()
    if query.group_by in ("document", "row"):
        total = documents if query.group_by == "document" else count
        hits = await _file_page(session, match, query)
    else:
        total, hits = await _parameter_page(session, match, query)
    end = query.offset + len(hits)
    return PcdSearchResponse(
        indexed_documents=indexed,
        incomplete_documents=incomplete,
        issues=issues,
        document_count=documents,
        row_count=count,
        group_by=query.group_by,
        result_count=total,
        hits=hits,
        next_offset=end if hits and end < total else None,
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


@asynccontextmanager
async def _cited_publication(
    session: AsyncSession, source_id: str, index_id: str, row_no: int | None, *, include_hidden: bool,
):
    """Resolve old and new chat links by the indexed publication, never by filename."""
    scope = _source_scope([source_id], include_hidden=include_hidden)
    query = _published(
        Document.id, Document.storage_path, PcdIndex.sha256, PcdIndex.input_id, PcdIndex.config_id, scope=scope,
    ).where(PcdIndex.id == index_id, PcdIndex.method != "unreadable")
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
        yield record
    except (OSError, ValidationError) as error:
        raise NotFoundError("PCD 原件不可用") from error
    if (await session.execute(query)).one_or_none() != record:
        raise ConflictError("PCD 已更新，请重新查询", code=ErrorCode.PCD_PUBLICATION_CHANGED, retryable=True)


async def pcd_page(
    session: AsyncSession, source_id: str, index_id: str, *, row_no: int | None = None, include_hidden: bool = False,
) -> bytes:
    async with _cited_publication(session, source_id, index_id, row_no, include_hidden=include_hidden) as record:
        return await asyncio.to_thread(
            _first_page, source_id, record.id, record.storage_path, record.sha256, record.bbox if row_no else None,
        )


def _cited_pdf(source_id: str, document_id: str, path: str, digest: str) -> bytes:
    _, raw, _ = publication_file_paths(settings.upload_dir, source_id, document_id, path, None, None)
    content = long_path(raw).read_bytes()
    if hashlib.sha256(content).hexdigest() != digest:
        raise ConflictError("PCD 原件已变更，请重新建库")
    return content


async def pcd_document(
    session: AsyncSession, source_id: str, index_id: str, row_no: int,
    view: Literal["pdf", "markdown"], engine_manager: EngineManager,
) -> bytes | str:
    """Only the signed-in Web client can request a full file behind a row citation."""
    async with _cited_publication(session, source_id, index_id, row_no, include_hidden=True) as record:
        if view == "pdf":
            return await asyncio.to_thread(_cited_pdf, source_id, record.id, record.storage_path, record.sha256)
        source = await session.get(Source, source_id)
        if source is None:
            raise NotFoundError("PCD 信源不可用")
        markdown = await engine_manager.get_document_markdown(record.config_id, record.input_id, source=source)
        if not markdown:
            return ""
        return rewrite_api_image_links(markdown, source_id, record.input_id)
