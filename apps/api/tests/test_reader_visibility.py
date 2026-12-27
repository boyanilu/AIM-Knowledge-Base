"""Run real reader queries against coexisting published, stale and legacy rows."""

from aimlab.sag.db.models import (
    Article,
    ArticleSection,
    Entity,
    EventEntity,
    SAGDataSourceManifest,
    SAGSourceManifest,
    SourceChunk,
    SourceEvent,
)

from sag_api.sag import RetrievedSection
from tests.test_jev_chat_evidence import chat_runtime as chat_runtime
from tests.test_jev_chat_evidence import event, section
from tests.test_source_version_engine import _graph


async def test_multi_source_graph_keeps_entities_in_their_events_namespace(chat_runtime):
    manager, sessions, source = chat_runtime
    async with sessions.begin() as session:
        session.add_all([
            event("selected"),
            SAGDataSourceManifest(data_source_id="parked", active=False),
            Entity(
                id="foreign", data_source_id="parked", entity_type_id="topic", type="topic",
                name="Parked", normalized_name="parked",
            ),
            EventEntity(id="cross-link", event_id="selected", entity_id="foreign"),
        ])
    graph = await manager.graph_for_sections(
        [section("selected"), RetrievedSection(source_config_id="parked", chunk_id="other")],
        {"cfg": source, "parked": None}, source_ids_by_config={"cfg": ("document",), "parked": ("other",)},
    )
    assert [item.id for item in graph.events] == ["selected"]
    assert graph.entities == graph.associations == []


async def test_graph_reads_do_not_resurrect_deleted_events(document_engine_manager):
    manager = document_engine_manager
    source, _, sessions, _ = await _graph(manager)
    partition = source.sag_source_config_id
    async with sessions.begin() as session:
        (await session.get(SourceEvent, "stale")).status = "DELETED"
        (await session.get(SourceEvent, "excluded")).status = "DELETED"

    # Matching the publication count proves neither generation ownership nor intent to restore.
    graph = await manager.source_graph(partition, ["new", "outside"], expected_event_count=4)
    async with sessions() as session:
        assert (await session.get(SourceEvent, "stale")).status == "DELETED"
        assert (await session.get(SourceEvent, "excluded")).status == "DELETED"
    assert {event.id: event.parent_id for event in graph.events} == {"parent": None, "child": "parent"}


async def test_graph_and_universe_filter_before_scoring_counting_and_paging(document_engine_manager):
    manager = document_engine_manager
    source, _, sessions, _ = await _graph(manager)
    partition = source.sag_source_config_id
    scope = {"source_ids": ("new",), "source": source}
    async with sessions.begin() as session:
        session.add(Entity(
            id="old-entity", data_source_id=partition, entity_type_id="type", type="topic",
            name="Old", normalized_name="old",
        ))
        await session.flush()
        session.add_all([
            EventEntity(id="old-link", entity_id="old-entity", event_id="stale"),
            EventEntity(id="shared-link", entity_id="entity", event_id="stale"),
        ])
    graph = await manager.graph_for_sections(
        [RetrievedSection(chunk_id="c-current", source_config_id=partition)],
        {partition: source}, source_ids_by_config={partition: ("new",)}, event_limit=1,
        event_scores={(partition, "stale"): 1.0},
    )
    assert [event.id for event in graph.events] == ["child"]
    assert [(item.id, item.heat) for item in await manager.list_entities(partition, **scope)] == [("entity", 1)]
    assert await manager.entity_context(partition, "entity", **scope) == ["child"]
    stats = await manager.universe_overview_stats(partition, **scope)
    assert (stats.event_count, stats.entity_count, stats.relation_count) == (2, 1, 1)
    timeline = await manager.universe_timeline(partition, source_revision="1", **scope)
    assert timeline.total_events == 2
    assert {b.event["id"] for b in timeline.bundles} == {"parent", "child"}
    for kind, hidden in (("event", "stale"), ("entity", "old-entity")):
        assert await manager.universe_node_detail(partition, kind, hidden, **scope) is None
        assert await manager.universe_expand(partition, kind, hidden, source_revision="1", **scope) is None
    expanded = await manager.universe_expand(partition, "entity", "entity", source_revision="1", **scope)
    assert expanded.anchor["related_count"] == expanded.returned == 1
    assert {node["id"] for node in expanded.neighbors} == {"child"}


async def test_chunk_references_and_documents_require_active_publication(document_engine_manager):
    manager = document_engine_manager
    source, _, sessions, _ = await _graph(manager)
    partition = source.sag_source_config_id
    async with sessions.begin() as session:
        current = await session.get(SourceChunk, "c-current")
        current.references = ["s-current", "s-old"]
        current.extra_data = {"header_repeated": True}
        session.add_all([
            SourceChunk(
                id="c-unmanaged", data_source_id=partition, source_type="ARTICLE", source_id="new", content="content",
            ),
            SourceChunk(
                id="c-pending", data_source_id=partition, source_type="ARTICLE", source_id="legacy",
                generation_id="pending", content="content",
            ),
        ])
        for marker in ("old", "current"):
            chunk = await session.get(SourceChunk, "c-" + marker)
            chunk.raw_content = "![figure](images/figure.png)"
            section = await session.get(ArticleSection, "s-" + marker)
            section.extra_data = {"section_metadata": {"role": "table_row"}}
        (await session.get(Article, "new")).extra_data = {"sag_pipeline": {"generation_id": "old"}}
    assert await manager.get_chunk(partition, "c-old") is None
    assert (await manager.get_chunk(partition, "c-current")).raw_content == "原始 current"
    assert [c["chunk_id"] for c in await manager.list_chunk_headings(partition, doc_sag_id="new")] == ["c-current"]
    matches = await manager.grep_chunks(partition, "content", source_ids=("new", "legacy"))
    assert {c["chunk_id"] for c in matches} == {"c-current", "c-legacy"}
    refs = await manager.image_reference_chunks(partition, "new", ["images/figure.png"], source=source)
    assert [c.chunk_id for c in refs.chunks] == ["c-current"]
    assert await manager.get_document_markdown(partition, "new") is None
    assert await manager.get_document_markdown(partition, "legacy") == "body-legacy"

    async with sessions.begin() as session:
        (await session.get(Article, "new")).extra_data = {"sag_pipeline": {"generation_id": "current"}}
    assert await manager.get_document_markdown(partition, "new") == "body-new"
    async with sessions.begin() as session:
        (await session.get(SAGSourceManifest, (partition, "new"))).status = "deleted"
    assert await manager.get_chunk(partition, "c-current") is None
    assert await manager.get_document_markdown(partition, "new") is None
    async with sessions.begin() as session:
        await session.merge(SAGDataSourceManifest(data_source_id=partition, active=False))
    assert await manager.get_document_markdown(partition, "legacy") is None
    assert await manager.grep_chunks(partition, "content") == []
    assert (await manager.source_graph(partition, ["outside"])).events == []
