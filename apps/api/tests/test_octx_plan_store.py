from __future__ import annotations

import uuid

import pytest

from tests.document_requests import UncommittedDocumentManager, processing_parameters


def test_installation_local_ids_are_deterministic_and_kind_isolated():
    from sag_api.sag.octx_ids import installation_local_id, relation_local_id

    namespace = uuid.UUID("9f38a52a-bceb-4d19-9889-7874cd049b43")
    octx_id = "018f5f7e-89ab-7def-8123-0123456789ab"

    chunk_id = installation_local_id(namespace, "chunk", octx_id)
    assert chunk_id == installation_local_id(str(namespace), "chunk", octx_id)
    assert chunk_id != installation_local_id(namespace, "event", octx_id)
    assert uuid.UUID(chunk_id).version == 5

    relation_id = relation_local_id(
        namespace,
        "event_entity",
        "018f5f7e-89ab-7def-8123-0123456789ac",
        "018f5f7e-89ab-7def-8123-0123456789ad",
    )
    assert relation_id == relation_local_id(
        namespace,
        "event_entity",
        "018f5f7e-89ab-7def-8123-0123456789ac",
        "018f5f7e-89ab-7def-8123-0123456789ad",
    )
    assert relation_id != relation_local_id(
        uuid.uuid4(),
        "event_entity",
        "018f5f7e-89ab-7def-8123-0123456789ac",
        "018f5f7e-89ab-7def-8123-0123456789ad",
    )


def test_installation_local_id_rejects_untyped_or_malformed_identity():
    from sag_api.sag.octx_ids import installation_local_id

    with pytest.raises(ValueError, match="record kind"):
        installation_local_id(uuid.uuid4(), "", str(uuid.uuid4()))
    with pytest.raises(ValueError, match="OCTX UUID"):
        installation_local_id(uuid.uuid4(), "chunk", "not-a-uuid")


def test_producer_id_map_reuses_octx_identity_across_exports(tmp_path):
    from sag_api.sag.octx_ids import ProducerIdMap

    path = tmp_path / "producer-ids.json"
    restored_id = "a1591305-4d99-4e27-97ee-85bd23ba8ef5"
    with ProducerIdMap(path) as ids:
        first = ids.exchange_id("chunk", "legacy-32-character-local-id")
        translated = ids.exchange_id("event", restored_id)
        preserved = ids.exchange_id(
            "entity",
            restored_id,
            extra_data={"octx": {"record_id": "018f5f7e-89ab-7def-8123-0123456789ff"}},
        )
        # The association is exported with just the restored local UUID.
        assert ids.exchange_id("entity", restored_id) == preserved

    with ProducerIdMap(path) as reopened:
        assert reopened.exchange_id("chunk", "legacy-32-character-local-id") == first
        assert reopened.exchange_id("entity", restored_id) == preserved
        assert reopened.exchange_id("event", restored_id) == translated
    assert uuid.UUID(first).version == 7
    assert translated == "a1591305-4d99-7e27-97ee-85bd23ba8ef5"
    assert preserved == "018f5f7e-89ab-7def-8123-0123456789ff"


def test_plan_store_persists_mappings_relations_and_primary_chunk(tmp_path):
    from sag_api.sag.octx_plan_store import OctxPlanStore

    namespace = uuid.UUID("9f38a52a-bceb-4d19-9889-7874cd049b43")
    document_id = "018f5f7e-89ab-7def-8123-0123456789a0"
    chunk_late = "018f5f7e-89ab-7def-8123-0123456789a1"
    chunk_early = "018f5f7e-89ab-7def-8123-0123456789a2"
    event_id = "018f5f7e-89ab-7def-8123-0123456789a3"
    entity_id = "018f5f7e-89ab-7def-8123-0123456789a4"

    path = tmp_path / "plan.sqlite3"
    with OctxPlanStore(path, namespace) as store:
        store.add_record(
            "chunk",
            {"id": chunk_late, "document_id": document_id, "ordinal": 9, "text": "late"},
        )
        store.add_record(
            "chunk",
            {"id": chunk_early, "document_id": document_id, "ordinal": 1, "text": "early"},
        )
        store.add_record("event", {"id": event_id, "title": "Event", "content": "Body"})
        store.add_record("entity", {"id": entity_id, "type": "topic", "name": "OCTX"})
        store.add_relation("chunk_event", {"chunk_id": chunk_late, "event_id": event_id})
        store.add_relation("chunk_event", {"chunk_id": chunk_early, "event_id": event_id})
        store.add_relation(
            "event_entity",
            {"event_id": event_id, "entity_id": entity_id, "weight": 1.25},
        )

        assert store.count("chunk") == 2
        assert store.local_id("event", event_id) != store.local_id("entity", entity_id)
        assert store.primary_chunk_id(event_id) == chunk_early
        assert store.chunk_ids_for_event(event_id) == [chunk_early, chunk_late]
        assert store.document_counts(document_id) == (2, 1)
        assert list(store.iter_records("chunk"))[0]["text"] == "late"

    with OctxPlanStore(path, namespace, create=False) as reopened:
        assert reopened.count("event_entity") == 1
        assert reopened.get_record("event", event_id)["title"] == "Event"


def test_plan_store_rolls_back_all_writes_on_invalid_relation(tmp_path):
    from sag_api.sag.octx_plan_store import OctxPlanError, OctxPlanStore

    path = tmp_path / "plan.sqlite3"
    namespace = uuid.uuid4()
    event_id, entity_id = str(uuid.uuid4()), str(uuid.uuid4())
    with pytest.raises(OctxPlanError, match="unknown entity"):
        with OctxPlanStore(path, namespace) as store:
            store.add_record("event", {"id": event_id})
            store.add_record("entity", {"id": entity_id, "type": "topic", "name": "OCTX"})
            store.ensure_entity_type("topic")
            store.add_relation("event_entity", {"event_id": event_id, "entity_id": entity_id})
            store.add_relation("event_entity", {"event_id": event_id, "entity_id": str(uuid.uuid4())})

    with OctxPlanStore(path, namespace, create=False) as reopened:
        assert reopened.count("event") == reopened.count("entity") == reopened.count("event_entity") == 0
        assert list(reopened.iter_entity_types()) == []


def test_plan_store_rejects_duplicates_and_dangling_relations(tmp_path):
    from sag_api.sag.octx_plan_store import OctxPlanError, OctxPlanStore

    namespace = uuid.uuid4()
    chunk_id = "018f5f7e-89ab-7def-8123-0123456789b1"
    event_id = "018f5f7e-89ab-7def-8123-0123456789b2"
    with OctxPlanStore(tmp_path / "plan.sqlite3", namespace) as store:
        store.add_record(
            "chunk",
            {
                "id": chunk_id,
                "document_id": "018f5f7e-89ab-7def-8123-0123456789b0",
                "ordinal": 0,
                "text": "body",
            },
        )
        with pytest.raises(OctxPlanError, match="duplicate"):
            store.add_record(
                "chunk",
                {
                    "id": chunk_id,
                    "document_id": "018f5f7e-89ab-7def-8123-0123456789b0",
                    "ordinal": 0,
                    "text": "changed",
                },
            )
        with pytest.raises(OctxPlanError, match="unknown event"):
            store.add_relation("chunk_event", {"chunk_id": chunk_id, "event_id": event_id})


def test_real_octx_structured_package_streams_into_plan_store(tmp_path, monkeypatch):
    from octx import create_octx
    from octx.sag_align import write_structured_to_workspace

    from sag_api.sag.octx_importer import build_structured_plan

    document_id = "018f5f7e-89ab-7def-8123-0123456789c0"
    chunk_id = "018f5f7e-89ab-7def-8123-0123456789c1"
    event_id = "018f5f7e-89ab-7def-8123-0123456789c2"
    entity_id = "018f5f7e-89ab-7def-8123-0123456789c3"
    workspace = tmp_path / "workspace"
    knowledge = workspace / "knowledge"
    knowledge.mkdir(parents=True)
    (knowledge / "index.md").write_text(
        '---\nokf_version: "1.0"\n---\n# Index\n\n- [Sample](sample.md)\n',
        encoding="utf-8",
    )
    (knowledge / "sample.md").write_text(
        "---\noctx:\n  document_id: " + document_id + "\n---\n# Sample\n\nStructured body.\n",
        encoding="utf-8",
    )
    report = write_structured_to_workspace(
        workspace,
        chunks=[{"id": chunk_id, "document_id": document_id, "ordinal": 0, "text": "Body"}],
        events=[{"id": event_id, "title": "Released", "content": "Body"}],
        entities=[{"id": entity_id, "type": "topic", "name": "OCTX"}],
        chunk_events=[{"chunk_id": chunk_id, "event_id": event_id}],
        event_entities=[{"event_id": event_id, "entity_id": entity_id, "weight": 1.0}],
    )
    assert not report.constraint_issues
    package_path = tmp_path / "source.octx"
    result = create_octx(
        workspace,
        output=package_path,
        name="Structured",
        capabilities={"sag-structured": "0.1"},
    )
    assert result.report.valid and result.report.fully_validated

    stats = build_structured_plan(
        package_path,
        tmp_path / "plan.sqlite3",
        "9f38a52a-bceb-4d19-9889-7874cd049b43",
    )

    assert stats.counts == {
        "chunks": 1,
        "events": 1,
        "entities": 1,
        "chunk_events": 1,
        "event_entities": 1,
    }
    assert stats.document_ids == (document_id,)

    monkeypatch.setattr("sag_api.sag.octx_importer.import_segment_ends", lambda total: (2, 4, total))
    commits = []

    def checkpoint(done, total):
        commits.append((done, total))
        if done == 4:
            raise RuntimeError("stopped after two commits")

    def build():
        return build_structured_plan(
            package_path, tmp_path / "resumable.sqlite3", "9f38a52a-bceb-4d19-9889-7874cd049b43",
            expected_records=6, on_commit=checkpoint,
        )

    with pytest.raises(RuntimeError, match="two commits"):
        build()
    assert build() == stats
    assert commits == [(2, 6), (4, 6), (6, 6)]


@pytest.mark.parametrize("total, expected", [(1, 1), (2000, 1), (2001, 2), (17978, 9), (100001, 10)])
def test_import_segment_ends_are_balanced_and_capped(total, expected):
    from sag_api.sag.octx_importer import import_segment_ends

    ends = import_segment_ends(total)
    assert len(ends) == expected
    assert ends[-1] == total
    lengths = [end - start for start, end in zip((0, *ends[:-1]), ends, strict=True)]
    assert min(lengths) > 0
    assert max(lengths) - min(lengths) <= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_structured_plan_imports_shadow_partition(tmp_path, monkeypatch, interrupted):
    from aimlab.sag.db.models import (
        Article,
        ArticleSection,
        DataSource,
        Entity,
        EventEntity,
        SourceChunk,
        SourceEvent,
    )
    from aimlab.sag.db.schema import create_missing_relation_tables
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from sag_api.sag.octx_importer import import_structured_plan
    from sag_api.sag.octx_plan_store import OctxPlanError, OctxPlanStore

    namespace = "9f38a52a-bceb-4d19-9889-7874cd049b43"
    document_id = "018f5f7e-89ab-7def-8123-0123456789d0"
    chunk_id = "018f5f7e-89ab-7def-8123-0123456789d1"
    root_event_id = "018f5f7e-89ab-7def-8123-0123456789d2"
    child_event_id = "018f5f7e-89ab-7def-8123-0123456789d3"
    entity_id = "018f5f7e-89ab-7def-8123-0123456789d4"
    long_root_title = "Long OCTX event title " + ("x" * 300)
    plan_path = tmp_path / "plan.sqlite3"
    with OctxPlanStore(plan_path, namespace) as store:
        store.add_record(
            "document",
            {
                "id": document_id,
                "path": "knowledge/sample.md",
                "metadata": {"title": "Sample"},
                "body": "# Sample\n\nBody",
            },
        )
        store.add_record(
            "chunk",
            {"id": chunk_id, "document_id": document_id, "ordinal": 0, "text": "Body"},
        )
        store.add_record(
            "event",
            {"id": root_event_id, "title": long_root_title, "content": "Root body"},
        )
        store.add_record(
            "event",
            {
                "id": child_event_id,
                "title": "Child",
                "content": "Child body",
                "parent_id": root_event_id,
                "level": 1,
            },
        )
        store.add_record("entity", {"id": entity_id, "type": "topic", "name": "OCTX"})
        store.ensure_entity_type("topic")
        for event_id in (root_event_id, child_event_id):
            store.add_relation("chunk_event", {"chunk_id": chunk_id, "event_id": event_id})
            store.add_relation(
                "event_entity",
                {"event_id": event_id, "entity_id": entity_id, "weight": 1.25},
            )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await create_missing_relation_tables(engine, "normal")
    try:
        commits = []

        async def record_commit(completed, total):
            commits.append((completed, total))
            if completed == 4:
                raise RuntimeError("lost receipt after first event commit")

        options = dict(source_config_id="shadow-source-config", source_name="Imported", session_factory=sessions)
        if interrupted:
            monkeypatch.setattr("sag_api.sag.octx_importer.import_segment_ends", lambda total: (3, 4, 6, total))
            options["on_commit"] = record_commit
            with pytest.raises(RuntimeError, match="lost receipt"):
                await import_structured_plan(plan_path, namespace, **options)
            async with sessions() as session:
                assert await session.scalar(select(func.count()).select_from(SourceEvent)) == 1
            options["resume"] = True
        stats = await import_structured_plan(plan_path, namespace, **options)
        if interrupted:
            assert commits == [(3, 7), (4, 7), (6, 7), (7, 7)]
        assert stats.counts == {
            "documents": 1,
            "chunks": 1,
            "events": 2,
            "entities": 1,
            "event_entities": 2,
        }
        async with sessions() as session:
            assert await session.get(DataSource, "shadow-source-config") is not None
            assert await session.scalar(select(func.count()).select_from(Article)) == 1
            assert await session.scalar(select(func.count()).select_from(ArticleSection)) == 1
            assert await session.scalar(select(func.count()).select_from(SourceChunk)) == 1
            assert await session.scalar(select(func.count()).select_from(SourceEvent)) == 2
            assert await session.scalar(select(func.count()).select_from(Entity)) == 1
            assert await session.scalar(select(func.count()).select_from(EventEntity)) == 2
            child = await session.scalar(select(SourceEvent).where(SourceEvent.title == "Child"))
            root = await session.scalar(select(SourceEvent).where(SourceEvent.title == long_root_title[:255]))
            assert child is not None and root is not None
            assert child.parent_id == root.id
            assert child.extra_data["octx"]["chunk_ids"] == [chunk_id]
            assert root.title == long_root_title[:255]
            assert root.extra_data["octx"]["original_title"] == long_root_title
        # A complete replay verifies the deferred parent too. Losing a
        # companion section must invalidate the checkpoint even when every
        # logical record and its primary key still exists.
        replayed = await import_structured_plan(plan_path, namespace, **options)
        assert replayed.counts == stats.counts
        async with sessions.begin() as session:
            await session.delete(await session.scalar(select(ArticleSection)))
        with pytest.raises(OctxPlanError, match="does not match"):
            await import_structured_plan(plan_path, namespace, **options)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_structured_plan_resumes_an_exactly_materialized_shadow_partition(tmp_path):
    from aimlab.sag.db.models import Article, DataSource
    from aimlab.sag.db.schema import create_missing_relation_tables
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from sag_api.sag.octx_importer import import_structured_plan
    from sag_api.sag.octx_plan_store import OctxPlanError, OctxPlanStore

    namespace = "9f38a52a-bceb-4d19-9889-7874cd049b43"
    plan_path = tmp_path / "plan.sqlite3"
    with OctxPlanStore(plan_path, namespace) as store:
        store.add_record(
            "document",
            {
                "id": "018f5f7e-89ab-7def-8123-0123456789d0",
                "path": "knowledge/sample.md",
                "metadata": {"title": "Sample"},
                "body": "# Sample",
            },
        )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await create_missing_relation_tables(engine, "normal")
    try:
        async with sessions() as session:
            session.add(
                DataSource(
                    id="shadow-source-config",
                    name="preprovisioned",
                    description="created by sag EngineManager",
                )
            )
            await session.commit()

        result = await import_structured_plan(
            plan_path,
            namespace,
            source_config_id="shadow-source-config",
            source_name="Imported",
            session_factory=sessions,
        )
        assert result.counts["documents"] == 1

        resumed = await import_structured_plan(
            plan_path,
            namespace,
            source_config_id="shadow-source-config",
            source_name="Imported",
            session_factory=sessions,
        )
        assert resumed.counts == result.counts

        # Same counts in the wrong installation must not acknowledge a replay.
        other_plan = tmp_path / "other.sqlite3"
        with OctxPlanStore(other_plan, namespace) as store:
            store.add_record(
                "document",
                {"id": "018f5f7e-89ab-7def-8123-0123456789d1", "body": "# Other"},
            )
        with pytest.raises(OctxPlanError, match="does not match"):
            await import_structured_plan(
                other_plan,
                namespace,
                source_config_id="shadow-source-config",
                source_name="Other",
                session_factory=sessions,
            )

        async with sessions() as session:
            source = await session.get(DataSource, "shadow-source-config")
            source.name = "occupied"
            session.add(
                Article(
                    id="existing-article",
                    data_source_id=source.id,
                    title="Existing",
                    content="Existing",
                    status="COMPLETED",
                )
            )
            await session.commit()

        with pytest.raises(OctxPlanError, match="refusing to overwrite"):
            await import_structured_plan(
                plan_path,
                namespace,
                source_config_id="shadow-source-config",
                source_name="Imported",
                session_factory=sessions,
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("retryable_receipt", [None, False, True])
async def test_knowledge_only_package_reuses_public_document_processing(tmp_path, retryable_receipt):
    from types import SimpleNamespace

    from document_requests import document_receipt
    from octx import create_octx

    from sag_api.core.errors import UpstreamError
    from sag_api.sag.incremental_processor import IncrementalDocumentProcessor
    from sag_api.sag.octx_importer import import_knowledge_package

    source = tmp_path / "source"
    source.mkdir()
    (source / "index.md").write_text(
        '---\nokf_version: "1.0"\n---\n# Index\n\n- [Doc](doc.md)\n',
        encoding="utf-8",
    )
    (source / "doc.md").write_text("# Doc\n\nKnowledge only.\n", encoding="utf-8")
    package = tmp_path / "knowledge.octx"
    create_octx(tmp_path / "workspace", source=source, output=package, name="Knowledge")
    target = SimpleNamespace(config={"engine": {"data_dir": str(tmp_path / "target")}})

    class Engine(UncommittedDocumentManager):
        paths: list[str] = []
        requests: list[dict] = []

        async def process_document(self, source_config_id, request_factory, **kwargs):
            assert source_config_id == "shadow-knowledge"
            assert kwargs["source"] is target
            processor = IncrementalDocumentProcessor(
                SimpleNamespace(resources=SimpleNamespace(prompts=SimpleNamespace(language="en"))),
                source_config_id,
                max_concurrency=1,
            )
            config, settings = processing_parameters()
            settings.llm_model = "first-extractor" if not self.requests else "changed-extractor"
            settings.embedding_model = "first-embedding" if not self.requests else "changed-embedding"
            request = await request_factory(processor, config, settings)
            self.paths.append(request.source.original_file.path)
            self.requests.append(request.model_dump(mode="json"))
            receipt = document_receipt(request, chunk_count=1, event_count=2, token_usage=3)
            if retryable_receipt is not None and len(self.requests) == 1:
                return receipt.model_copy(update={
                    "status": "failed", "checkpoint": "indexed", "retryable": retryable_receipt,
                    "failure_code": "dependency_unavailable", "failure_message": "temporary vector outage",
                    "result": None,
                })
            return receipt

    saved: list[dict] = []

    async def on_checkpoint(value: dict) -> None:
        saved.append(value)

    engine = Engine()
    checkpoint = {}
    if retryable_receipt is not None:
        with pytest.raises(UpstreamError, match="temporary vector outage") as caught:
            await import_knowledge_package(
                package, tmp_path / "controlled", source_config_id="shadow-knowledge",
                engine_manager=engine, source=target, checkpoint=checkpoint, on_checkpoint=on_checkpoint,
            )
        assert caught.value.code == "dependency_unavailable"
        assert caught.value.retryable is retryable_receipt
        assert caught.value.layer.value == "engine"
        assert checkpoint["documents"]["knowledge/doc.md"]["process_request"] == engine.requests[0]
        if not retryable_receipt:
            return
    result = await import_knowledge_package(
        package,
        tmp_path / "controlled",
        source_config_id="shadow-knowledge",
        engine_manager=engine,
        source=target,
        checkpoint=checkpoint,
        on_checkpoint=on_checkpoint,
    )

    assert result.counts == {"documents": 1, "chunks": 1, "events": 2}
    assert len(engine.paths) == (2 if retryable_receipt else 1)
    if retryable_receipt:
        assert engine.requests[0] == engine.requests[1]
    assert (tmp_path / "controlled" / "00000000.md").is_file()
    published = saved[-1]["documents"]["knowledge/doc.md"]
    assert published["status"] == "ready"
    assert published["extraction_model"]["model"] == "first-extractor"
    assert published["vector_identity"]["model"] == "first-embedding"


def test_sag_compatibility_validator_rejects_overflowing_title_before_write(tmp_path):
    from sag_api.sag.octx_importer import _SAG_LIMITS, _validate_sag_compatibility
    from sag_api.sag.octx_plan_store import OctxPlanError, OctxPlanStore

    namespace = uuid.UUID("9f38a52a-bceb-4d19-9889-7874cd049b43")
    document_id = "018f5f7e-89ab-7def-8123-0123456789b0"
    chunk_id = "018f5f7e-89ab-7def-8123-0123456789b1"
    event_id = "018f5f7e-89ab-7def-8123-0123456789b2"
    entity_id = "018f5f7e-89ab-7def-8123-0123456789b3"
    path = tmp_path / "plan.sqlite3"
    with OctxPlanStore(path, namespace) as store:
        store.add_record(
            "document",
            {
                "id": document_id,
                "path": "knowledge/doc.md",
                "metadata": {"title": "T" * (_SAG_LIMITS["article_title"] + 1)},
                "body": "Body",
            },
        )
        store.add_record(
            "chunk",
            {"id": chunk_id, "document_id": document_id, "ordinal": 0, "text": "Body"},
        )
        store.add_record("event", {"id": event_id, "title": "Event", "content": "Body"})
        store.add_record("entity", {"id": entity_id, "type": "topic", "name": "OCTX"})
        store.add_relation("chunk_event", {"chunk_id": chunk_id, "event_id": event_id})
        with pytest.raises(OctxPlanError, match="document title exceeds"):
            _validate_sag_compatibility(store)


def test_sag_compatibility_validator_rejects_event_without_chunk_relation(tmp_path):
    from sag_api.sag.octx_importer import _validate_sag_compatibility
    from sag_api.sag.octx_plan_store import OctxPlanError, OctxPlanStore

    namespace = uuid.UUID("9f38a52a-bceb-4d19-9889-7874cd049b43")
    document_id = "018f5f7e-89ab-7def-8123-0123456789c0"
    event_id = "018f5f7e-89ab-7def-8123-0123456789c1"
    path = tmp_path / "plan.sqlite3"
    with OctxPlanStore(path, namespace) as store:
        store.add_record(
            "document",
            {
                "id": document_id,
                "path": "knowledge/doc.md",
                "metadata": {"title": "OK"},
                "body": "Body",
            },
        )
        store.add_record("event", {"id": event_id, "title": "Orphan", "content": "Body"})
        with pytest.raises(OctxPlanError, match="event has no chunk relation"):
            _validate_sag_compatibility(store)


def test_sag_compatibility_validator_rejects_empty_entity_identity(tmp_path):
    from sag_api.sag.octx_importer import _validate_sag_compatibility
    from sag_api.sag.octx_plan_store import OctxPlanError, OctxPlanStore

    namespace = uuid.UUID("9f38a52a-bceb-4d19-9889-7874cd049b43")
    entity_id = "018f5f7e-89ab-7def-8123-0123456789d0"
    path = tmp_path / "plan.sqlite3"
    with OctxPlanStore(path, namespace) as store:
        store.add_record(
            "entity",
            {"id": entity_id, "type": "topic", "name": ""},
        )
        with pytest.raises(OctxPlanError, match="entity has empty name"):
            _validate_sag_compatibility(store)
