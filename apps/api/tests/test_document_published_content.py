"""Publication body and count policy using real business and engine SQL stores."""

from uuid import uuid4

import pytest
from aimlab.sag.db.models import Article, ArticleParseStatus, DataSource
from sqlalchemy import delete

from sag_api.api.v1.documents import get_parsed
from sag_api.core.config import Settings
from sag_api.core.db import SessionLocal, init_db
from sag_api.core.errors import ConflictError, NotFoundError
from sag_api.core.paths import storage_id
from sag_api.db.models import Document, Source
from sag_api.enums import DocumentStatus
from sag_api.sag import EngineManager
from sag_api.services.document_service import _refresh_source_counts, read_document_lines


@pytest.fixture
async def publication_body(tmp_path):
    await init_db()
    raw = tmp_path / "document.md"
    raw.write_text("# Unpublished candidate\n", encoding="utf-8")
    async with SessionLocal() as session:
        source = Source(name="publication-body", sag_source_config_id=uuid4().hex)
        session.add(source)
        await session.flush()
        document = Document(
            source_id=source.id,
            filename="document.md",
            storage_path=str(raw),
            status=DocumentStatus.PAUSED,
            sag_source_id=uuid4().hex,
            chunk_count=3,
            event_count=5,
        )
        session.add(document)
        await session.commit()
    manager = EngineManager(
        Settings(
            _env_file=None,
            data_dir=str(tmp_path / "engine"),
            embedding_schema_dimensions=2,
            embedding_request_dimensions=2,
        )
    )
    try:
        await manager.provision(source.sag_source_config_id)
        factory = await manager.get_sag_session_factory(source.sag_source_config_id)
        async with factory() as session:
            await session.merge(DataSource(id=source.sag_source_config_id, name="publication-body"))
            session.add(
                Article(
                    id=document.sag_source_id,
                    data_source_id=source.sag_source_config_id,
                    document_id=document.id,
                    title="document",
                    content="# Published original\n",
                    status="COMPLETED",
                    parse_status=ArticleParseStatus.COMPLETED,
                )
            )
            await session.commit()
        yield manager, source, document
    finally:
        await manager.aclose_all()
        async with SessionLocal() as session:
            await session.execute(delete(Source).where(Source.id == source.id))
            await session.commit()


@pytest.fixture
async def publication_evidence(publication_body):
    from aimlab.sag.db.models import Entity, EntityType, EventEntity, SourceChunk, SourceEvent

    manager, source, document = publication_body
    entity_id, hidden_entity_id = uuid4().hex, uuid4().hex
    published_chunk, hidden_chunk = uuid4().hex, uuid4().hex
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as session:
        kind = EntityType(id=uuid4().hex, type="person", name="人物")
        session.add(kind)
        await session.flush()
        session.add_all(
            [
                Entity(
                    id=entity_id,
                    data_source_id=source.sag_source_config_id,
                    entity_type_id=kind.id,
                    type="person",
                    name="Published person",
                    normalized_name="published",
                    description="Published description",
                ),
                Entity(
                    id=hidden_entity_id,
                    data_source_id=source.sag_source_config_id,
                    entity_type_id=kind.id,
                    type="person",
                    name="Candidate person",
                    normalized_name="candidate",
                    description="Hidden description",
                ),
            ]
        )
        await session.flush()
        # Candidate associations precede the published one and dominate unqualified heat.
        for index in range(4):
            event = SourceEvent(
                id=uuid4().hex,
                data_source_id=source.sag_source_config_id,
                source_type="ARTICLE",
                source_id="candidate-input",
                title=f"Hidden event {index}",
                summary="hidden-candidate-context",
                content="hidden-candidate-context",
                status="COMPLETED",
                chunk_id=hidden_chunk,
            )
            session.add(event)
            await session.flush()
            session.add_all(
                [
                    EventEntity(id=uuid4().hex, event_id=event.id, entity_id=entity_id),
                    EventEntity(id=uuid4().hex, event_id=event.id, entity_id=hidden_entity_id),
                ]
            )
        event = SourceEvent(
            id=uuid4().hex,
            data_source_id=source.sag_source_config_id,
            source_type="ARTICLE",
            source_id=document.sag_source_id,
            title="Published event",
            summary="published-original-context",
            content="published-original-context",
            status="COMPLETED",
            chunk_id=published_chunk,
        )
        session.add(event)
        await session.flush()
        session.add(EventEntity(id=uuid4().hex, event_id=event.id, entity_id=entity_id))
        session.add_all(
            [
                SourceChunk(
                    id=hidden_chunk,
                    data_source_id=source.sag_source_config_id,
                    source_type="ARTICLE",
                    source_id="candidate-input",
                    content="hidden-candidate-chunk",
                    rank=0,
                ),
                SourceChunk(
                    id=published_chunk,
                    data_source_id=source.sag_source_config_id,
                    source_type="ARTICLE",
                    source_id=document.sag_source_id,
                    content="published-original-chunk",
                    rank=1,
                ),
            ]
        )
        await session.commit()
    return manager, source, document, entity_id, published_chunk, hidden_chunk


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["stable", "none", "graph", "chunk", "graph_existing"])
async def test_search_tool_graph_and_sparse_evidence_keep_one_publication(publication_evidence, stage, monkeypatch):
    from aimlab.sag.db.models import SourceEvent
    from sqlalchemy import select

    from sag_api.sag import RetrievedSection, SearchOutcome
    from sag_api.tools import builtin
    from sag_api.tools.base import ToolContext

    manager, source, document, _entity, published_chunk, *_ = publication_evidence
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as session:
        events = (await session.scalars(select(SourceEvent))).all()
    scores = {
        (source.sag_source_config_id, event.id): 0.99 if event.source_id == "candidate-input" else 0.8
        for event in events
    }

    async def recall(*args, **kwargs):
        return scores

    async def retrieve(*args, **kwargs):
        sections = (
            [
                RetrievedSection(
                    source_config_id=source.sag_source_config_id,
                    source_id=document.sag_source_id,
                    chunk_id=published_chunk,
                    content="published-original-chunk",
                    score=0.8,
                )
            ]
            if stage == "graph_existing"
            else []
        )
        return SearchOutcome(query="Acme", sections=sections)

    async def switch():
        async with SessionLocal() as session:
            saved = await session.get(Document, document.id)
            saved.sag_source_id = "candidate-input"
            await session.commit()

    monkeypatch.setattr(builtin, "recall_event_scores", recall)
    monkeypatch.setattr(builtin, "retrieve_relevant_sections", retrieve)
    if stage == "none":
        async with SessionLocal() as session:
            saved = await session.get(Document, document.id)
            saved.sag_source_id = None
            await session.commit()
    elif stage in {"graph", "graph_existing"}:
        original = manager.graph_for_sections

        async def graph(*args, **kwargs):
            result = await original(*args, **kwargs)
            await switch()
            return result

        monkeypatch.setattr(manager, "graph_for_sections", graph)
    elif stage == "chunk":
        original = manager.get_chunk

        async def chunk(*args, **kwargs):
            result = await original(*args, **kwargs)
            await switch()
            return result

        monkeypatch.setattr(manager, "get_chunk", chunk)
    result = await builtin.SearchContextTool().invoke(
        {"query": "Acme", "top_k": 1},
        ToolContext(
            engine_manager=manager,
            sources=[source],
        ),
    )
    assert "hidden-candidate" not in result.content
    if stage == "stable":
        assert "published-original-chunk" in result.content
        assert [item.source_id for item in result.data["sections"]] == [document.sag_source_id]
        assert [event.title for event in result.data["_graph"].events] == ["Published event"]
        assert len(result.citations) == 1
    else:
        assert "published-original" not in result.content
        assert result.citations == [] and result.data["event_count"] == 0


@pytest.mark.asyncio
async def test_rest_event_graph_omits_unpublished_direct_event_hits(publication_evidence):
    from aimlab.sag.db.models import SourceEvent
    from sqlalchemy import select

    from sag_api.api.v1.search import _event_graph_fields

    manager, source, *_ = publication_evidence
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as session:
        events = (await session.scalars(select(SourceEvent))).all()
    fields = await _event_graph_fields(
        manager,
        [],
        {source.sag_source_config_id: source},
        event_scores={
            (source.sag_source_config_id, event.id): 0.99 if event.source_id == "candidate-input" else 0.8
            for event in events
        },
    )
    assert [event.title for event in fields["events"]] == ["Published event"]
    assert [entity.name for entity in fields["entities"]] == ["Published person"]
    assert len(fields["relations"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["global", "source", "stream"])
@pytest.mark.parametrize("strategy", [None, "multi_jev"])
@pytest.mark.parametrize("channel", ["jev", "query_chunk_fallback"])
async def test_jev_search_events_follow_ranked_evidence_without_extra_chunk_events(
    publication_evidence, monkeypatch, entry, strategy, channel,
):
    """Independent vector hits and chunk expansion must not replace the ranked result."""
    import json

    import httpx
    from aimlab.sag.db.models import SourceEvent
    from sqlalchemy import select

    from sag_api.core.deps import get_engine_manager
    from sag_api.main import app
    from sag_api.sag import RetrievedSection, SearchOutcome

    manager, source, document, _entity, history_chunk, hidden_chunk = publication_evidence
    manager._settings.search_strategy = "multi_jev"
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    hq_chunk, hq_id, extra_id = uuid4().hex, uuid4().hex, uuid4().hex
    async with factory() as session:
        history = await session.scalar(select(SourceEvent).where(SourceEvent.chunk_id == history_chunk))
        hidden = await session.scalar(select(SourceEvent).where(SourceEvent.chunk_id == hidden_chunk).limit(1))
        history_id, hidden_id = history.id, hidden.id
        session.add_all([
            SourceEvent(
                id=hq_id, data_source_id=source.sag_source_config_id,
                source_type="ARTICLE", source_id=document.sag_source_id, chunk_id=hq_chunk,
                title="Cedar headquarters", summary="Harbor City", content="Harbor City", status="COMPLETED", rank=1,
            ),
            SourceEvent(
                id=extra_id, data_source_id=source.sag_source_config_id,
                source_type="ARTICLE", source_id=document.sag_source_id, chunk_id=hq_chunk,
                title="Unscored event in the same chunk", summary="Unscored", content="Unscored",
                status="COMPLETED", rank=0,
            ),
        ])
        await session.commit()

    async def search_many(_targets, query, **kwargs):
        return SearchOutcome(query=query, sections=[
            RetrievedSection(
                source_config_id=source.sag_source_config_id, source_id=document.sag_source_id,
                chunk_id=hq_chunk, content="Cedar HQ", score=0.87,
                metadata={"score_source": channel, **({"event_ids": [hq_id, hidden_id]} if channel == "jev" else {})},
            ),
            RetrievedSection(
                source_config_id=source.sag_source_config_id, source_id=document.sag_source_id,
                chunk_id=history_chunk, content="Cedar history", score=0.24,
                metadata={"score_source": channel, **({"event_ids": [history_id]} if channel == "jev" else {})},
            ),
        ], stats={"effective_strategy": "multi_jev", "ranking": {"method": "jev", "fallback_reason": None}})

    async def vector_events(*args, **kwargs):
        # This old independent recall incorrectly took precedence over JEV.
        return {(source.sag_source_config_id, history_id): 1.0,
                (source.sag_source_config_id, hq_id): 1.0,
                (source.sag_source_config_id, extra_id): 1.0}

    monkeypatch.setattr(manager, "search_many", search_many)
    monkeypatch.setattr(manager, "search_event_scores", vector_events)
    app.dependency_overrides[get_engine_manager] = lambda: manager
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                registered = await client.post("/api/v1/auth/register", json={
                    "email": f"jev-event-{uuid4().hex}@t.com", "password": "password123",
                })
                assert registered.status_code == 201, registered.text
                payload = {"query": "Cedar", "source_ids": [source.id], "top_k": 3}
                if strategy is not None:
                    payload["strategy"] = strategy
                path = f"/api/v1/sources/{source.id}/search" if entry == "source" else "/api/v1/search"
                if entry == "stream":
                    path += "/stream"
                response = await client.post(path, json=payload, headers={
                    "Authorization": f"Bearer {registered.json()['access_token']}",
                })
                assert response.status_code == 200, response.text
                if entry == "stream":
                    from tests.test_search_stream import _events
                    responses = [data for name, data in _events(response.text) if name in {"result", "completed"}]
                    assert len(responses) == 2
                else:
                    responses = [json.loads(response.content)]
                for result in responses:
                    assert [item["score"] for item in result["sections"]] == [0.87, 0.24]
                    if channel == "jev":
                        assert [(item["id"], item["score"]) for item in result["events"]] == [
                            (hq_id, 0.87), (history_id, 0.24),
                        ]
                        assert result["source_hits"][0]["max_score"] == 0.87
                    else:
                        assert result["events"] == [] and result["source_hits"] == []
    finally:
        app.dependency_overrides.pop(get_engine_manager, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["source", "global"])
async def test_rest_search_discards_old_body_when_publication_switches_during_graph(
    publication_evidence,
    monkeypatch,
    entry,
):
    from sag_api.api.v1 import search as routes
    from sag_api.sag import RetrievedSection, SearchOutcome
    from sag_api.schemas.search import GlobalSearchRequest, SearchRequest

    manager, source, document, _entity, chunk_id, *_ = publication_evidence

    async def retrieve(*args, **kwargs):
        return SearchOutcome(
            query="Acme",
            sections=[
                RetrievedSection(
                    source_config_id=source.sag_source_config_id,
                    source_id=document.sag_source_id,
                    chunk_id=chunk_id,
                    content="published-original-chunk",
                    score=0.8,
                )
            ],
        )

    async def recall(*args, **kwargs):
        return {}

    original = manager.graph_for_sections

    async def graph(*args, **kwargs):
        result = await original(*args, **kwargs)
        async with SessionLocal() as session:
            saved = await session.get(Document, document.id)
            saved.sag_source_id = "candidate-input"
            await session.commit()
        return result

    monkeypatch.setattr(routes, "retrieve_relevant_sections", retrieve)
    monkeypatch.setattr(routes, "recall_event_scores", recall)
    monkeypatch.setattr(manager, "graph_for_sections", graph)
    async with SessionLocal() as session:
        if entry == "source":
            response = await routes.search(
                source.id,
                SearchRequest(query="Acme", top_k=1),
                _user=None,
                session=session,
                engine_manager=manager,
                llm=None,
            )
        else:
            prepared = await routes._prepare_global_search(
                session,
                manager,
                GlobalSearchRequest(query="Acme", source_ids=[source.id], top_k=1),
            )
            assert prepared.outcome.sections == []
            response = prepared.response
    assert response.sections == [] and response.events == [] and response.entities == []
    assert response.relations == [] and response.source_hits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("publication", ["published", "none"])
async def test_universe_timeline_scopes_results_counts_and_entity_heat(publication_evidence, publication):
    from sag_api.services.universe_query import universe_timeline

    manager, source, document, *_ = publication_evidence
    async with SessionLocal() as session:
        if publication == "none":
            saved = await session.get(Document, document.id)
            saved.sag_source_id = None
            await session.commit()
        page = await universe_timeline(
            session,
            manager,
            user_id="publication-test",
            source_id=source.id,
            limit=1,
            direction="older",
            cursor=None,
            snapshot_id=None,
        )
    assert page["total_events"] == (1 if publication == "published" else 0)
    assert len(page["bundles"]) == (1 if publication == "published" else 0)
    if publication == "published":
        bundle = page["bundles"][0]
        assert bundle["event"]["label"] == "Published event"
        assert bundle["ordinal"] == 0
        assert [(node["label"], node["related_count"]) for node in bundle["nodes"]] == [("Published person", 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["expand", "detail"])
@pytest.mark.parametrize("kind,candidate", [("event", False), ("event", True), ("entity", False), ("entity", True)])
async def test_universe_nodes_require_published_associations(publication_evidence, entry, kind, candidate):
    from aimlab.sag.db.models import Entity, SourceEvent
    from sqlalchemy import select

    from sag_api.services.universe_query import universe_expand, universe_node_detail

    manager, source, _document, entity_id, *_ = publication_evidence
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as session:
        if kind == "event":
            node_id = await session.scalar(
                select(SourceEvent.id).where(
                    SourceEvent.title == ("Hidden event 0" if candidate else "Published event"),
                )
            )
        else:
            node_id = (
                await session.scalar(select(Entity.id).where(Entity.normalized_name == "candidate"))
                if candidate
                else entity_id
            )

    async def read(session):
        if entry == "expand":
            return await universe_expand(
                session,
                manager,
                user_id="publication-test",
                source_id=source.id,
                node_kind=kind,
                node_id=node_id,
                limit=1,
                cursor=None,
                snapshot_id=None,
                after=None,
                before=None,
            )
        return await universe_node_detail(session, manager, kind, node_id, source_id=source.id)

    async with SessionLocal() as session:
        if candidate:
            with pytest.raises(NotFoundError):
                await read(session)
            return
        response = await read(session)
    if entry == "expand":
        assert response["anchor"]["related_count"] == 1
        assert len(response["nodes"]) == 1
        assert response["nodes"][0]["label"] == ("Published person" if kind == "event" else "Published event")
    elif kind == "event":
        assert response["evidence"]["content"] == "published-original-chunk"


@pytest.mark.asyncio
async def test_universe_overview_counts_only_published_relations(publication_evidence):
    from sqlalchemy import select

    from sag_api.db.models import UniversePartition, User
    from sag_api.services.universe_service import rebuild_universe_overview

    manager, source, *_ = publication_evidence
    async with SessionLocal() as session:
        user = User(email=f"publication-{uuid4().hex}@test", password_hash="unused")
        session.add(user)
        await session.commit()
        try:
            overview = await rebuild_universe_overview(session, manager, user_id=user.id)
            partition = await session.scalar(
                select(UniversePartition).where(
                    UniversePartition.overview_id == overview.id,
                    UniversePartition.source_id == source.id,
                    UniversePartition.kind == "source",
                )
            )
            assert (partition.event_count, partition.entity_count, partition.relation_count) == (1, 1, 1)
            assert sum(bucket["count"] for bucket in partition.time_buckets) == 1
        finally:
            await session.execute(delete(User).where(User.id == user.id))
            await session.commit()


@pytest.mark.asyncio
async def test_unqualified_legacy_universe_aggregate_is_not_reused(publication_evidence):
    from sag_api.db.models import UniverseOverview, UniversePartition, User
    from sag_api.services.universe_query import universe_manifest
    from sag_api.services.universe_service import _previous_source_stats

    _manager, source, *_ = publication_evidence
    async with SessionLocal() as session:
        user = User(email=f"publication-{uuid4().hex}@test", password_hash="unused")
        session.add(user)
        await session.flush()
        overview = UniverseOverview(
            user_id=user.id,
            schema_version=3,
            is_active=True,
            status="ready",
            source_count=1,
            event_count=5,
            entity_count=2,
            relation_count=9,
        )
        session.add(overview)
        await session.flush()
        session.add(
            UniversePartition(
                overview_id=overview.id,
                user_id=user.id,
                source_id=source.id,
                kind="source",
                key=source.id,
                label=source.name,
                x=0,
                y=0,
                event_count=5,
                entity_count=2,
                relation_count=9,
            )
        )
        await session.commit()
        try:
            assert await _previous_source_stats(session, user.id) == {}
            manifest = await universe_manifest(session, user_id=user.id)
            partition = next(item for item in manifest["partitions"] if item["source_id"] == source.id)
            assert manifest["version"] is None
            assert partition["event_count"] == 0
            assert manifest["counts"]["entities"] == 0
            assert manifest["counts"]["relations"] == 0
        finally:
            await session.execute(delete(User).where(User.id == user.id))
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["rest", "mcp"])
async def test_outline_rejects_unqualified_legacy_input(publication_evidence, entry):
    manager, source, document, *_ = publication_evidence
    async with SessionLocal() as session:
        saved = await session.get(Document, document.id)
        saved.control_revision = 0
        await session.commit()
        if entry == "rest":
            from sag_api.api.v1.knowledge import outline

            with pytest.raises(NotFoundError):
                await outline(source.id, document_id=document.id, _user=None, session=session, engine_manager=manager)
            return
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    from sag_api.mcp.server import build_source_mcp, use_scope

    with use_scope(manager, (source,)):
        async with connect(build_source_mcp()) as client:
            await client.initialize()
            response = await client.call_tool("outline", {"document_id": document.id})
            text = "\n".join(block.text for block in response.content if block.type == "text")
    assert "尚无大纲" in text


@pytest.mark.asyncio
async def test_outline_keeps_all_chunks_across_batch_and_distinguishes_same_name(publication_body):
    from aimlab.sag.db.models import SourceChunk

    from sag_api.api.v1.knowledge import outline

    manager, source, document = publication_body
    partition = source.sag_source_config_id
    factory = await manager.get_sag_session_factory(partition)

    def chunk(rank):
        raw = {0: "# Details\nparent", 300: "## Details\nchild"}.get(rank, "continuation")
        return SourceChunk(
            id=f"part-{rank}", data_source_id=partition, source_type="ARTICLE", source_id=document.sag_source_id,
            article_id=document.sag_source_id, content=raw, raw_content=raw, heading="Details", rank=rank,
        )

    async with factory.begin() as session:
        article = await session.get(Article, document.sag_source_id)
        article.content = "# Details\nparent\n\n## Details\nchild"
        session.add_all([chunk(rank) for rank in range(300)])
    for count in (300, 301):
        if count == 301:
            async with factory.begin() as session:
                session.add(chunk(300))
        async with SessionLocal() as session:
            response = await outline(source.id, document.id, _user=None, session=session, engine_manager=manager)
        assert [row.chunk_id for row in response.outline] == [f"part-{i}" for i in range(count)]
        assert response.outline[299].path == ["Details"]
        if count == 301:
            assert response.outline[300].path == ["Details", "Details"]
    limited = await manager.list_chunk_headings(partition, source=source, doc_sag_id=document.sag_source_id, limit=1)
    assert [row["chunk_id"] for row in limited] == ["part-0"]


@pytest.mark.asyncio
async def test_entity_routes_filter_before_limiting_and_label_substring_matches(publication_evidence):
    import httpx
    from aimlab.sag.db.models import Entity, EventEntity, SourceEvent
    from fastapi import FastAPI
    from sqlalchemy import select

    from sag_api.api.v1.knowledge import router
    from sag_api.client_access.allowlist import client_allowed
    from sag_api.core.deps import get_current_user, get_engine_manager

    manager, source, document, original, *_ = publication_evidence
    partition = source.sag_source_config_id
    factory = await manager.get_sag_session_factory(partition)
    async with factory.begin() as session:
        kind = (await session.get(Entity, original)).entity_type_id
        event = await session.scalar(select(SourceEvent.id).where(SourceEvent.source_id == document.sag_source_id))
        names = [f"A-{i:03}-CAD" for i in range(200)] + ["CAD", "CAD/CAM"]
        session.add_all([
            Entity(id=f"item-{i}", name=name, normalized_name=name.casefold(), type="person",
                   entity_type_id=kind, data_source_id=partition)
            for i, name in enumerate(names)
        ])
        await session.flush()
        session.add_all([
            EventEntity(id=uuid4().hex, event_id=event, entity_id=f"item-{i}") for i in range(len(names))
        ])
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: None
    app.dependency_overrides[get_engine_manager] = lambda: manager
    path = f"/sources/{source.id}/entities"
    assert client_allowed("GET", "/client/v1/api" + path + "/context")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        for suffix, params, name, kind in [
            ("/cad/context", {}, "CAD", "exact"),
            ("/context", {"name": "CAD/CAM"}, "CAD/CAM", "exact"),
            ("/context", {"name": "CAM"}, "CAD/CAM", "substring"),
        ]:
            result = await client.get(path + suffix, params=params)
            assert result.status_code == 200, result.text
            assert (result.json()["name"], result.json()["match_type"]) == (name, kind)


@pytest.mark.asyncio
async def test_agent_entity_prefers_an_exact_name_in_later_sources_and_labels_fallback(monkeypatch):
    from types import SimpleNamespace

    from sag_api.services import insight_service
    from sag_api.tools.base import ToolContext
    from sag_api.tools.builtin import GetEntityTool

    async def lookup(_manager, source, _name):
        return SimpleNamespace(id=source.id, name=source.name, type="tool"), [source.name]

    monkeypatch.setattr(insight_service, "find_entity_context", lookup)
    sources = [SimpleNamespace(id="first", name="A-CAD"), SimpleNamespace(id="second", name="CAD")]
    ctx = ToolContext(engine_manager=SimpleNamespace(), sources=sources)
    result = await GetEntityTool().invoke({"name": "cad"}, ctx)
    assert result.data["source_id"] == "second" and result.data["match_type"] == "exact"
    ctx.sources = sources[:1]
    result = await GetEntityTool().invoke({"name": "cad"}, ctx)
    assert result.data["match_type"] == "substring" and "部分名称匹配" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("publication", ["published", "none"])
async def test_entity_heat_scope_precedes_limit(publication_evidence, publication):
    from sag_api.services.insight_service import list_entities

    manager, source, document, entity_id, *_ = publication_evidence
    if publication == "none":
        async with SessionLocal() as session:
            saved = await session.get(Document, document.id)
            saved.sag_source_id = None
            await session.commit()
    rows = await list_entities(manager, source, limit=1)
    assert [(row.id, row.heat) for row in rows] == ([(entity_id, 1)] if publication == "published" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["rest", "mcp"])
@pytest.mark.parametrize("name", ["Published person", "Candidate person"])
async def test_entity_context_entries_hide_candidate_contributions(publication_evidence, entry, name):
    manager, source, *_ = publication_evidence
    if entry == "rest":
        from sag_api.api.v1.knowledge import entity_context

        async with SessionLocal() as session:
            if name == "Candidate person":
                with pytest.raises(NotFoundError):
                    await entity_context(source.id, name, _user=None, session=session, engine_manager=manager)
                return
            response = await entity_context(source.id, name, _user=None, session=session, engine_manager=manager)
            text = response.context
    else:
        from mcp.shared.memory import create_connected_server_and_client_session as connect

        from sag_api.mcp.server import build_source_mcp, use_scope

        with use_scope(manager, (source,)):
            async with connect(build_source_mcp()) as client:
                await client.initialize()
                response = await client.call_tool("get_entity", {"name": name})
                assert not response.isError
                text = "\n".join(block.text for block in response.content if block.type == "text")
        if name == "Candidate person":
            assert "未找到" in text
            return
    assert "hidden-candidate" not in text
    assert "published-original-context" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["rest", "mcp"])
@pytest.mark.parametrize("candidate", [False, True])
async def test_citation_entries_require_current_publication(publication_evidence, entry, candidate):
    manager, source, _document, _entity, published_chunk, hidden_chunk = publication_evidence
    chunk_id = hidden_chunk if candidate else published_chunk
    if entry == "rest":
        from sag_api.api.v1.sources import get_chunk

        async with SessionLocal() as session:
            if candidate:
                with pytest.raises(NotFoundError):
                    await get_chunk(source.id, chunk_id, _user=None, session=session, engine_manager=manager)
                return
            response = await get_chunk(source.id, chunk_id, _user=None, session=session, engine_manager=manager)
            text = response["content"]
    else:
        from mcp.shared.memory import create_connected_server_and_client_session as connect

        from sag_api.mcp.server import build_source_mcp, use_scope

        with use_scope(manager, (source,)):
            async with connect(build_source_mcp()) as client:
                await client.initialize()
                response = await client.call_tool("get_chunk", {"chunk_id": chunk_id})
                assert not response.isError
                text = "\n".join(block.text for block in response.content if block.type == "text")
        if candidate:
            assert "未找到" in text
            return
    assert "hidden-candidate" not in text
    assert "published-original-chunk" in text


@pytest.mark.parametrize(
    "markdown, heading, expected",
    [
        ("# A\ntext\n# B\ntext", "B", ("exact", 4, 4)),
        ("# A\ntext\n# A\ntext", "A", ("none", None, None)),
        ("~~~\n# A\n~~~\n# [A](url)\nother", "A", ("heading", 4, None)),
        ("# A\ntext\ntext", "A", ("heading", 1, None)),
    ],
)
def test_citation_line_lookup_does_not_guess_from_rank(markdown, heading, expected):
    from sag_api.sag import ChunkInfo
    from sag_api.services.citation_preview import locate_chunk

    chunk = ChunkInfo(chunk_id="c", heading=heading, content="text", raw_content="**text**", rank=42)
    location = locate_chunk(markdown, chunk)
    assert (location.match, location.start_line, location.end_line) == expected


@pytest.mark.asyncio
async def test_citation_preview_uses_published_table_offsets_and_rechecks_version(publication_body, monkeypatch):
    from aimlab.sag.db.models import ArticleSection, SourceChunk

    from sag_api.services.citation_preview import citation_chunk, citation_preview

    manager, source, document = publication_body
    row, header = "| 同行 |\n", "| 说明 |\n| --- |\n"
    body = "# 章节\n" + header + row * 2
    chunk_id, section_id = uuid4().hex, uuid4().hex
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as store:
        article = await store.get(Article, document.sag_source_id)
        article.content = body
        store.add(ArticleSection(
            id=section_id, article_id=article.id, rank=2, heading="章节", content=row, raw_content=row,
            extra_data={"section_metadata": {
                "role": "table_row", "start_index": body.rindex(row), "end_index": len(body),
            }},
        ))
        store.add(SourceChunk(
            id=chunk_id, data_source_id=source.sag_source_config_id, source_type="ARTICLE",
            source_id=article.id, content=header + row, heading="章节", raw_content=header + row,
            references=[section_id], extra_data={"header_repeated": True},
        ))
        await store.commit()

    async with SessionLocal() as session:
        _, target = await citation_chunk(session, source, chunk_id, manager)
        params = {"chunk_id": chunk_id, "revision": target.descriptor().revision, "view": "markdown"}
        preview = await citation_preview(session, source, manager, **params)
        assert preview.markdown == body and not preview.has_original_markdown
        assert preview.location.match == "exact" and preview.location.start_line == 5

        async def switched(*args, **kwargs):
            async with SessionLocal() as writer:
                saved = await writer.get(Document, document.id)
                saved.sag_source_id = uuid4().hex
                await writer.commit()
            return body

        monkeypatch.setattr(manager, "get_document_markdown", switched)
        with pytest.raises(ConflictError):
            await citation_preview(session, source, manager, **params)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["rest", "mcp"])
@pytest.mark.parametrize("publication", ["published", "none", "switch_during_read"])
async def test_grep_entries_filter_publications_before_limit(publication_body, entry, publication, monkeypatch):
    """An unfiltered entry exposes a candidate or lets it occupy the only result slot."""
    from aimlab.sag.db.models import SourceChunk

    manager, source, document = publication_body
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as session:
        session.add_all(
            [
                SourceChunk(
                    id=uuid4().hex,
                    data_source_id=source.sag_source_config_id,
                    source_type="ARTICLE",
                    source_id="unpublished-candidate",
                    heading="Candidate",
                    content="KEYWORD hidden-candidate",
                    rank=0,
                ),
                SourceChunk(
                    id=uuid4().hex,
                    data_source_id=source.sag_source_config_id,
                    source_type="ARTICLE",
                    source_id=document.sag_source_id,
                    heading="Published",
                    content="KEYWORD published-original",
                    rank=1,
                ),
            ]
        )
        await session.commit()
    if publication == "none":
        async with SessionLocal() as session:
            stored = await session.get(Document, document.id)
            stored.sag_source_id = None
            await session.commit()
    elif publication == "switch_during_read":
        original_grep = manager.grep_chunks

        async def switched(*args, **kwargs):
            rows = await original_grep(*args, **kwargs)
            async with SessionLocal() as session:
                stored = await session.get(Document, document.id)
                stored.sag_source_id = "unpublished-candidate"
                await session.commit()
            return rows

        monkeypatch.setattr(manager, "grep_chunks", switched)
    if entry == "rest":
        from sag_api.api.v1.knowledge import grep

        async with SessionLocal() as session:
            response = await grep(
                source.id,
                pattern="KEYWORD",
                limit=1,
                _user=None,
                session=session,
                engine_manager=manager,
            )
        assert response.count == (1 if publication == "published" else 0)
        content = "\n".join(match.snippet for match in response.matches)
    else:
        from mcp.shared.memory import create_connected_server_and_client_session as connect

        from sag_api.mcp.server import build_source_mcp, use_scope

        with use_scope(manager, (source,)):
            async with connect(build_source_mcp()) as client:
                await client.initialize()
                response = await client.call_tool("grep", {"pattern": "KEYWORD", "limit": 1})
                assert not response.isError
                content = "\n".join(block.text for block in response.content if block.type == "text")
    assert "hidden-candidate" not in content
    assert ("published-original" in content) is (publication == "published")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,revision,input_present,available",
    [
        (DocumentStatus.PAUSED, 1, True, True),
        (DocumentStatus.FAILED, 1, True, True),
        (DocumentStatus.EXTRACTING, 1, True, True),
        (DocumentStatus.PENDING, 1, False, False),
        (DocumentStatus.READY, 0, True, False),
        (DocumentStatus.DELETING, 1, True, False),
        (DocumentStatus.DELETE_FAILED, 1, True, False),
    ],
)
async def test_line_read_uses_only_qualified_published_content(
    publication_body,
    status,
    revision,
    input_present,
    available,
):
    manager, source, document = publication_body
    document.status = status
    document.control_revision = revision
    if not input_present:
        document.sag_source_id = None

    lines = await read_document_lines(document, source, manager)

    assert lines == (["# Published original\n"] if available else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [DocumentStatus.PAUSED, DocumentStatus.FAILED, DocumentStatus.EXTRACTING])
async def test_parsed_endpoint_keeps_prior_publication_readable(publication_body, status):
    manager, source, document = publication_body
    async with SessionLocal() as session:
        saved = await session.get(Document, document.id)
        saved.status = status
        await session.commit()
        response = await get_parsed(
            source_id=source.id,
            document_id=document.id,
            _user=None,
            session=session,
            engine_manager=manager,
        )

    assert response.body == b"# Published original\n"


@pytest.mark.asyncio
async def test_asset_links_follow_visible_publications(publication_body, tmp_path, monkeypatch):
    from pathlib import Path

    import httpx

    from sag_api.core.config import settings
    from sag_api.core.deps import get_current_user, get_current_user_or_connector, get_engine_manager
    from sag_api.db.models import Job
    from sag_api.enums import JobStatus, JobType
    from sag_api.main import app
    from sag_api.parsing.mineru_artifacts import rewrite_image_links
    from tests.document_requests import document_request

    manager, source, document = publication_body
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    monkeypatch.setitem(app.dependency_overrides, get_engine_manager, lambda: manager)
    for dependency in (get_current_user, get_current_user_or_connector):
        monkeypatch.setitem(app.dependency_overrides, dependency, lambda: None)
    root = tmp_path / storage_id(source.id)
    engine_session = await manager.get_sag_session_factory(source.sag_source_config_id)
    base = f"/api/v1/sources/{source.id}"

    async def publish_image(doc, image, *, legacy=False):
        job_id = uuid4().hex
        filename = "报告 (1).pdf"
        if legacy:
            raw = root / f"{doc.id}_{filename}"
        else:
            raw = root / ".document-candidates" / doc.id / job_id / filename
        cache = Path(f"{raw}.parsed.mineru-v1.md")
        asset = cache.with_suffix(".assets") / "images" / "page.jpg"
        asset.parent.mkdir(parents=True)
        asset.write_bytes(image)
        raw.write_bytes(b"%PDF-1.4")
        markdown = rewrite_image_links("![](images/page.jpg)", asset.parent.parent.name, {"images/page.jpg": image})
        cache.write_text(markdown, encoding="utf-8")
        request = document_request(source.sag_source_config_id, source_id=uuid4().hex, content=markdown)
        doc.filename, doc.storage_path = filename, str(raw)
        doc.sag_source_id = request.source.descriptor.source_id
        doc.published_operation_id = None if legacy else request.context.operation_id
        doc.status = DocumentStatus.READY
        async with SessionLocal() as session:
            await session.merge(doc)
            if not legacy:
                session.add(Job(
                    id=job_id, type=JobType.PROCESS_DOCUMENT, status=JobStatus.SUCCEEDED,
                    source_id=source.id, document_id=doc.id,
                    payload={
                        "process_request": request.model_dump(mode="json"),
                        "parsed_artifact": {"path": str(cache)},
                    },
                ))
            await session.commit()
        async with engine_session() as session:
            session.add(Article(
                id=doc.sag_source_id, data_source_id=source.sag_source_config_id, document_id=doc.id,
                title=filename, content=markdown, status="COMPLETED", parse_status=ArticleParseStatus.COMPLETED,
            ))
            await session.commit()
        return asset

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        async def preview_link(doc):
            parsed = await client.get(f"{base}/documents/{doc.id}/parsed")
            assert parsed.status_code == 200, parsed.text
            link = parsed.text.removeprefix("![](").removesuffix(")")
            assert link.startswith(f"{base}/assets/")
            return link

        await publish_image(document, b"first upload", legacy=True)
        initial_url = await preview_link(document)
        legacy_url = initial_url.partition("?")[0]
        assert initial_url != legacy_url
        for url in (initial_url, legacy_url):
            assert (await client.get(url)).content == b"first upload"

        peer = Document(id=uuid4().hex, source_id=source.id)
        await publish_image(peer, b"peer")
        peer_url = await preview_link(peer)
        await publish_image(document, b"new publication")
        current_url = await preview_link(document)
        assert current_url.partition("?")[0] == peer_url.partition("?")[0]
        assert (await client.get(current_url)).content == b"new publication"
        assert (await client.get(peer_url)).content == b"peer"
        for url in (initial_url, legacy_url):
            assert (await client.get(url)).status_code == 404

        current_image = await publish_image(document, b"next run")
        next_url = await preview_link(document)
        assert next_url.partition("?")[0] == current_url.partition("?")[0]
        assert (await client.get(current_url)).status_code == 404
        assert (await client.get(next_url)).content == b"next run"

        old_document = Document(id=uuid4().hex, source_id=source.id)
        old_image = await publish_image(old_document, b"legacy", legacy=True)
        old_url = (await preview_link(old_document)).partition("?")[0]
        assert (await client.get(old_url)).content == b"legacy"
        for state in (DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED):
            async with SessionLocal() as session:
                for owner in (document, old_document):
                    (await session.get(Document, owner.id)).status = state
                await session.commit()
            assert current_image.is_file() and old_image.is_file()
            for url in (next_url, old_url):
                assert (await client.get(url)).status_code == 404
            assert (await client.get(peer_url)).content == b"peer"


@pytest.mark.asyncio
async def test_parsed_endpoint_rejects_unqualified_legacy_pointer(publication_body):
    manager, source, document = publication_body
    async with SessionLocal() as session:
        saved = await session.get(Document, document.id)
        saved.status = DocumentStatus.READY
        saved.control_revision = 0
        await session.commit()
        with pytest.raises((ConflictError, NotFoundError)):
            await get_parsed(
                source_id=source.id,
                document_id=document.id,
                _user=None,
                session=session,
                engine_manager=manager,
            )


@pytest.mark.asyncio
async def test_paused_candidate_retains_published_source_counts(publication_body):
    _manager, source, _document = publication_body
    async with SessionLocal() as session:
        saved = await session.get(Source, source.id)
        await _refresh_source_counts(session, saved)
        await session.commit()

        assert saved.document_count == 1
        assert saved.chunk_count == 3
        assert saved.event_count == 5


@pytest.mark.asyncio
async def test_graph_reads_only_qualified_publications(publication_body):
    from aimlab.sag.db.models import SourceEvent

    from sag_api.services.insight_service import get_source_graph

    manager, source, document = publication_body
    unpublished_input = uuid4().hex
    async with SessionLocal() as session:
        source.document_count = 3
        session.add(source)
        session.add_all(
            [
                Document(source_id=source.id, filename="first-candidate.md", storage_path="/test/candidate.md"),
                Document(
                    source_id=source.id,
                    filename="legacy-incomplete.md",
                    storage_path="/test/legacy.md",
                    status=DocumentStatus.EXTRACTING,
                    sag_source_id=unpublished_input,
                    control_revision=0,
                ),
            ]
        )
        await session.commit()
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as session:
        session.add_all(
            [
                SourceEvent(
                    id=uuid4().hex,
                    data_source_id=source.sag_source_config_id,
                    source_type="ARTICLE",
                    source_id=input_id,
                    title=title,
                    summary=title,
                    content=title,
                )
                for input_id, title in [
                    (document.sag_source_id, "Published event"),
                    (unpublished_input, "Unpublished event"),
                ]
            ]
        )
        await session.commit()
    async with SessionLocal() as session:
        graph = await get_source_graph(session, manager, source)

    assert [node.id for node in graph.documents] == [document.id]
    assert [event.title for event in graph.events] == ["Published event"]
    assert graph.counts.documents == 1


@pytest.mark.asyncio
async def test_yielded_candidate_is_queued_without_losing_its_publication(publication_body):
    from sag_api.db.models import Job
    from sag_api.enums import JobStatus, JobType
    from sag_api.jobs.inproc import _mark_document_queued

    _manager, source, document = publication_body
    async with SessionLocal() as session:
        saved = await session.get(Document, document.id)
        saved.status = DocumentStatus.EXTRACTING
        saved.processing_stage = "extracting"
        saved.processing_run_id = uuid4().hex
        job = Job(
            type=JobType.PROCESS_DOCUMENT,
            status=JobStatus.QUEUED,
            source_id=source.id,
            document_id=document.id,
            payload={"control_revision": 1},
        )
        session.add(job)
        await session.commit()
        await _mark_document_queued(session, job)
        await session.commit()
        await session.refresh(saved)

        assert saved.status == DocumentStatus.PENDING
        assert saved.processing_stage == "queued"
        assert saved.processing_run_id is None
        assert saved.sag_source_id == document.sag_source_id
        assert saved.chunk_count == 3 and saved.event_count == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["source", "document"])
async def test_export_selects_prior_publication_while_candidate_is_paused(publication_body, scope):
    from sag_api.services.octx_export import create_document_export_transfer, create_export_transfer

    _manager, source, document = publication_body

    class Queue:
        async def enqueue(self, _job_id):
            pass

    async with SessionLocal() as session:
        if scope == "source":
            transfer = await create_export_transfer(session, source.id, version=None, job_queue=Queue())
        else:
            transfer = await create_document_export_transfer(
                session,
                source.id,
                document.id,
                version=None,
                job_queue=Queue(),
            )
        assert transfer.checkpoint["selected_document_ids"] == [document.id]
        assert transfer.checkpoint["selected_article_ids"] == [document.sag_source_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [DocumentStatus.READY, DocumentStatus.PAUSED, DocumentStatus.FAILED])
async def test_vector_identity_follows_publication_while_replacement_is_unfinished(publication_body, status):
    from types import SimpleNamespace

    from sag_api.sag.document_vector_identity import refresh_source_vector_identity
    from sag_api.sag.octx_vector_protocol import embedding_identity

    _manager, source, document = publication_body
    old_identity = embedding_identity(
        SimpleNamespace(model="published-model", base_url="https://local.invalid", dimensions=2)
    )
    other_identity = {**old_identity, "model": "candidate-model"}
    async with SessionLocal() as session:
        document = await session.get(Document, document.id)
        document.status = status
        document.vector_identity = old_identity
        session.add_all(
            [
                Document(
                    source_id=source.id,
                    filename="first-candidate.md",
                    storage_path="candidate.md",
                    status=DocumentStatus.PAUSED,
                    vector_identity=other_identity,
                ),
                Document(
                    source_id=source.id,
                    filename="unqualified-legacy.md",
                    storage_path="legacy.md",
                    status=DocumentStatus.PAUSED,
                    sag_source_id="incomplete-legacy",
                    control_revision=0,
                    vector_identity=other_identity,
                ),
            ]
        )
        await session.commit()
        source = await session.get(Source, source.id)
        await refresh_source_vector_identity(session, source)
        assert source.config["octx_vector_identity_state"] == "known"
        assert source.config["octx_vector_identity"] == old_identity
