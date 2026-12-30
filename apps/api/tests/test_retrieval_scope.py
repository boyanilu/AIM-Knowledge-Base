"""Publication and source changes during MCP, Agent and Web requests."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from sag_api.api.v1 import search, sources
from sag_api.core import db
from sag_api.core.config import Settings
from sag_api.core.errors import NotFoundError
from sag_api.db.models import Document, Source, User
from sag_api.enums import DocumentStatus
from sag_api.mcp import server
from sag_api.sag import ChunkInfo, GraphEventInfo, RetrievedSection, SearchOutcome, SourceGraphInfo
from sag_api.schemas.search import GlobalSearchRequest
from sag_api.services import image_retrieval, insight_service, universe_service
from sag_api.services.retrieval_service import (
    get_published_chunk,
    publication_snapshot,
    published_document_inputs,
    recall_event_scores,
)
from sag_api.services.source_service import list_mcp_scope_sources, search_source_candidates
from sag_api.tools import builtin
from sag_api.tools.base import ToolContext
from tests.test_source_version_visibility import sessions as sessions


@pytest.fixture
async def scope(sessions, monkeypatch):
    monkeypatch.setattr(db, "SessionLocal", sessions)
    monkeypatch.setattr(search, "SessionLocal", sessions)
    async with sessions() as session:
        source = await session.get(Source, "source")
    section = RetrievedSection(
        chunk_id="chunk", source_config_id=source.sag_source_config_id, source_id="local",
        content="keyword evidence", score=0.99,
    )
    manager = SimpleNamespace(
        settings=Settings(_env_file=None, embedding_model="qwen3-vl-embedding",
                          embedding_base_url="https://fixture.invalid/api/v1", search_strategy="vector"),
        search_many=AsyncMock(return_value=SearchOutcome(query="keyword", sections=[section])),
        graph_for_sections=AsyncMock(return_value=SourceGraphInfo()), aclose_all=AsyncMock(),
    )
    return source, manager


async def _call(mcp, name, **args):
    blocks, _ = await mcp.call_tool(name, args)
    return blocks[0].text


async def test_stdio_refreshes_default_scope_and_partition_each_call(scope, sessions, monkeypatch):
    source, manager = scope
    manager.grep_chunks = AsyncMock(return_value=[])
    mcp = server.build_source_mcp()

    async def run():
        assert "local.md" in await _call(mcp, "list_documents")
        async with sessions.begin() as session:
            await session.execute(update(Source).values(hidden=True))
        assert "local.md" not in await _call(mcp, "list_documents")
        async with sessions() as session:
            selected = await list_mcp_scope_sources(session, source.id)
        with server.use_scope(manager, selected):
            await _call(mcp, "grep", pattern="keyword")
        manager.grep_chunks.assert_awaited_once()
        async with sessions.begin() as session:
            await session.execute(update(Source).values(hidden=False, sag_source_config_id="restored"))
        assert await published_document_inputs([source]) == {"old-partition": ()}
        await _call(mcp, "grep", pattern="keyword")
        assert manager.grep_chunks.await_args.args[0] == "restored"

    monkeypatch.setattr(server, "get_source_mcp", lambda: mcp)
    monkeypatch.setattr(mcp, "run_stdio_async", run)
    monkeypatch.setattr("sag_api.sag.EngineManager", lambda settings: manager)
    monkeypatch.setattr("sag_api.services.settings_service.apply_startup_overrides", AsyncMock())
    await server.serve_stdio()


@pytest.mark.parametrize("tool", ["read", "outline"])
async def test_mcp_document_rechecks_the_exact_revision(scope, sessions, tool):
    source, manager = scope

    async def republish(*args, **kwargs):
        async with sessions.begin() as session:
            await session.execute(update(Document).values(published_operation_id="new"))
        return "# old evidence"

    manager.get_document_markdown = republish
    manager.list_chunk_headings = AsyncMock(return_value=[{"heading": "old evidence", "chunk_id": "chunk"}])
    with server.use_scope(manager, [source]):
        result = await _call(server.build_source_mcp(), tool, document_id="local")
    assert result == "（未找到该文档）"


async def test_grep_keeps_unchanged_publications_only(scope, sessions):
    source, manager = scope
    async with sessions.begin() as session:
        await session.execute(update(Document).values(is_active=True))

    async def grep(*args, **kwargs):
        async with sessions.begin() as session:
            await session.execute(update(Document).where(Document.id == "local").values(published_operation_id="new"))
        return [
            {"source_id": pub, "heading": pub, "chunk_id": pub, "snippet": pub} for pub in ("local", "parked")
        ]

    manager.grep_chunks = grep
    with server.use_scope(manager, [source]):
        result = await _call(server.build_source_mcp(), "grep", pattern="keyword")
    assert "local" not in result and "parked" in result


@pytest.mark.parametrize("lookup", ["chunk", "entity"])
async def test_scoped_read_survives_an_unrelated_publication(scope, sessions, lookup):
    source, manager = scope
    chunk = SimpleNamespace(publication_id="local", content="evidence")
    entity = SimpleNamespace(id="e", name="keyword")

    async def read(*args, source_ids, **kwargs):
        assert source_ids == ("local",)
        async with sessions.begin() as session:
            await session.execute(update(Document).where(Document.id == "parked").values(is_active=True))
        return chunk if lookup == "chunk" else ["evidence"]

    if lookup == "chunk":
        manager.get_chunk = read
        assert await get_published_chunk(manager, source, "chunk") is chunk
    else:
        manager.list_entities = AsyncMock(return_value=[entity])
        manager.entity_context = read
        assert await insight_service.find_entity_context(manager, source, "keyword") == (entity, ["evidence"])


@pytest.mark.parametrize(("changed", "publication", "visible"), [
    ("parked", "local", True), ("local", "local", False), ("parked", None, False),
])
@pytest.mark.parametrize("remove", [True, False])
async def test_chunk_route_rechecks_only_the_known_owner(scope, sessions, changed, publication, visible, remove):
    source, manager = scope
    async with sessions.begin() as session:
        await session.execute(update(Source).values(active_snapshot_id=None))
        await session.execute(update(Document).values(is_active=True))

    async def read(*args, source_ids, **kwargs):
        assert source_ids == ("local", "parked")
        async with sessions.begin() as session:
            changes = {"status": DocumentStatus.DELETING} if remove else {"published_operation_id": "new"}
            await session.execute(update(Document).where(Document.id == changed).values(**changes))
        return ChunkInfo(chunk_id="chunk", publication_id=publication, content="A first")

    manager.get_chunk = read
    async with sessions() as session:
        request = sources.get_chunk(source.id, "chunk", session=session, engine_manager=manager)
        if visible:
            assert (await request)["content"] == "A first"
        else:
            with pytest.raises(NotFoundError):
                await request


@pytest.fixture
async def peer(sessions):
    source = Source(id="other", name="Other", sag_source_config_id="other-config")
    async with sessions.begin() as session:
        session.add(source)
        await session.flush()
        session.add(Document(
            id="other-doc", source_id=source.id, filename="b.md", storage_path="b.md",
            status=DocumentStatus.READY, sag_source_id="b",
        ))
    return source


@pytest.mark.parametrize("caller", ["web", "agent"])
@pytest.mark.parametrize("change", ["append", "delete", "republish", "same-source-append", "own-revision"])
async def test_event_evidence_survives_unrelated_publication_updates(scope, sessions, peer, caller, change):
    source, manager = scope
    config = source.sag_source_config_id
    current = change != "own-revision"

    async def events(_query, selected, **kwargs):
        assert set(selected) == {config, peer.sag_source_config_id}
        async with sessions.begin() as session:
            if change == "append":
                session.add(Document(
                    id="other-extra", source_id=peer.id, filename="extra.md", storage_path="extra.md",
                    status=DocumentStatus.READY, sag_source_id="extra",
                ))
            elif change == "same-source-append":
                await session.execute(update(Document).where(Document.id == "parked").values(is_active=True))
            else:
                target = "other-doc" if current else "local"
                changes = (
                    {"status": DocumentStatus.DELETING} if change == "delete" else {"published_operation_id": "v2"}
                )
                await session.execute(update(Document).where(Document.id == target).values(**changes))
        return {(config, "event-A"): 0.8}

    manager.search_event_scores = AsyncMock(side_effect=events)
    manager.graph_for_sections.return_value = SourceGraphInfo(events=[GraphEventInfo(
        id="event-A", title="Evidence", source_id="local", source_config_id=config, chunk_id="chunk", score=0.8,
    )])
    if caller == "web":
        async with sessions() as session:
            result = await search.global_search(
                SimpleNamespace(state=SimpleNamespace(auth_kind="jwt")),
                GlobalSearchRequest(query="keyword", image_top_k=0, source_ids=[source.id, peer.id]),
                SimpleNamespace(id="user"), session, manager, SimpleNamespace(configured=False),
            )
        assert bool(result.sections) == bool(result.events) == current
        if current:
            assert result.events[0].score == 0.8
            assert "publication_id" not in result.events[0].model_dump()
    else:
        manager.settings.embedding_model = "text-embedding-3-small"
        result = await builtin.SearchContextTool().invoke({"query": "keyword"}, ToolContext(manager, [source, peer]))
        assert bool(result.citations) == bool(result.data["event_count"]) == current
    manager.search_event_scores.assert_awaited_once()
    if current:
        assert manager.graph_for_sections.await_args.kwargs["event_scores"] == {(config, "event-A"): 0.8}


@pytest.mark.parametrize("during_retry", ["none", "republish", "failure"])
async def test_event_recall_rechecks_only_surviving_inputs_once(scope, sessions, peer, during_retry):
    source, manager = scope
    config = source.sag_source_config_id
    other = peer.sag_source_config_id
    async with sessions.begin() as session:
        await session.execute(update(Document).where(Document.id == "parked").values(is_active=True))

    async def events(_query, selected, *, source_ids_by_config, **kwargs):
        if other in selected:
            assert source_ids_by_config == {config: ("local", "parked"), other: ("b",)}
            async with sessions.begin() as session:
                (await session.get(Document, "parked")).published_operation_id = "v2"
            return {(other, "peer"): 0.9, (config, "first"): 0.8, (config, "old"): 0.7}
        assert source_ids_by_config == {config: ("local",)}
        if during_retry == "failure":
            raise RuntimeError("simulated retry failure")
        if during_retry == "republish":
            async with sessions.begin() as session:
                (await session.get(Document, "local")).published_operation_id = "v3"
        return {(config, "first"): 0.8}

    manager.search_event_scores = AsyncMock(side_effect=events)
    scores = await recall_event_scores(manager, "q", {config: source, other: peer})
    expected = {(other, "peer"): 0.9}
    if during_retry == "none":
        expected[config, "first"] = 0.8
    assert scores == expected
    assert manager.search_event_scores.await_count == 2


@pytest.mark.parametrize("tool", ["mcp", "agent"])
@pytest.mark.parametrize("change", ["delete", "hide", "explicit"])
async def test_text_and_images_share_final_visibility(scope, sessions, monkeypatch, tool, change):
    source, manager = scope
    explicit = change == "explicit"

    async def visible():
        async with sessions() as session:
            return await search_source_candidates(session, [source.id] if explicit else None)

    async def recall(settings, query):
        async with sessions.begin() as session:
            if change == "delete":
                await session.execute(update(Document).values(status=DocumentStatus.DELETING))
                return image_retrieval.ImageRecall(query)
            await session.execute(update(Source).values(hidden=True))
        hit = SimpleNamespace(source_id=source.id, publication_id="local", caption="figure", image_url="/asset")
        return image_retrieval.ImageRecall(query, hits=[hit])

    if tool == "mcp":
        monkeypatch.setattr(image_retrieval, "recall_images", recall)
        with server.use_scope(manager, [source], include_hidden=explicit):
            text = await _call(server.build_source_mcp(), "search", query="keyword")
    else:
        monkeypatch.setattr(builtin, "recall_images", recall)
        ctx = ToolContext(manager, [source], resolve_visible_sources=visible)
        result = await builtin.SearchContextTool().invoke({"query": "keyword"}, ctx)
        assert bool(result.citations) == explicit
        assert bool(result.data["sections"]) == explicit and result.data["event_count"] == 0
        text = result.content
    assert ("evidence" in text) == explicit
    assert ("/asset" in text) == explicit
    manager.search_many.assert_awaited_once()


async def test_stream_skips_summary_if_source_hidden_after_initial_result(scope, sessions):
    _, manager = scope
    llm = SimpleNamespace(configured=True, stream_complete=AsyncMock())
    async with sessions() as session:
        response = await search.global_search_stream(
            GlobalSearchRequest(query="keyword", image_top_k=0), None, session, manager, llm,
        )
        stream = response.body_iterator
        assert json.loads((await anext(stream))["data"])["sections"]
        async with sessions.begin() as current:
            await current.execute(update(Source).values(hidden=True))
        final = await anext(stream)
        assert final["event"] == "completed" and not json.loads(final["data"])["sections"]
        await stream.aclose()
    llm.stream_complete.assert_not_called()


async def test_stream_checks_owners_separately_for_shared_publication_ids(scope, sessions):
    source, _ = scope
    other = Source(id="other", name="Other", sag_source_config_id="second-partition")
    async with sessions.begin() as session:
        session.add(other)
        await session.flush()
        session.add(Document(
            id="other-doc", source_id=other.id, filename="other.md", storage_path="other.md",
            status=DocumentStatus.READY, sag_source_id="local",
        ))

    snapshot = await publication_snapshot([source, other])
    sections = [
        RetrievedSection(source_config_id=s.sag_source_config_id, source_id="local", content=s.name)
        for s in (source, other)
    ]
    first = snapshot.stream_check(sections[:1], include_hidden=False)
    both = snapshot.stream_check(sections, include_hidden=False)
    assert first and both and await first() and await both()
    async with sessions.begin() as session:
        await session.execute(update(Document).where(Document.id == "other-doc").values(published_operation_id="new"))
    assert await first() and not await both()


@pytest.mark.parametrize("change", ["hide", "republish"])
async def test_stream_does_not_forward_invalidated_deltas(scope, sessions, change):
    _, manager = scope
    provider = []

    async def generate(messages):
        if change == "republish":
            yield "visible"
        async with sessions.begin() as current:
            if change == "republish":
                await current.execute(update(Document).values(published_operation_id="new"))
            else:
                await current.execute(update(Source).values(hidden=True))
        try:
            yield "outdated [1]"
            provider.append("continued")
        finally:
            provider.append("closed")

    async with sessions() as session:
        response = await search.global_search_stream(
            GlobalSearchRequest(query="keyword", image_top_k=0), None, session, manager,
            SimpleNamespace(configured=True, stream_complete=generate),
        )
        events = [event async for event in response.body_iterator]
    assert events[0]["event"] == "result" and events[-1]["event"] == "completed"
    deltas = [json.loads(event["data"])["delta"] for event in events if event["event"] == "summary.delta"]
    assert deltas == (["visible"] if change == "republish" else [])
    assert provider == ["closed"]
    assert not json.loads(events[-1]["data"])["sections"]


@pytest.mark.parametrize("change", ["hide", "republish", "append"])
async def test_exploration_rechecks_evidence_in_the_write_transaction(scope, sessions, monkeypatch, change):
    from sqlalchemy import select

    _, manager = scope
    save = universe_service.save_exploration

    async def race(*args, **kwargs):
        # The pre-save check already succeeded. A different writer commits
        # before the exploration can acquire its own connection.
        async with sessions.begin() as writer:
            if change == "hide":
                await writer.execute(update(Source).values(hidden=True))
            elif change == "republish":
                await writer.execute(
                    update(Document).where(Document.id == "local").values(published_operation_id="new")
                )
            else:
                await writer.execute(update(Document).where(Document.id == "parked").values(is_active=True))
        return await save(*args, **kwargs)

    monkeypatch.setattr(universe_service, "save_exploration", race)
    async with sessions() as session:
        user = User(id="reader", email="reader@example.invalid", password_hash="fixture")
        session.add(user)
        await session.commit()
        response = await search.global_search(
            SimpleNamespace(state=SimpleNamespace(auth_kind="jwt")),
            GlobalSearchRequest(query="keyword", image_top_k=0, save_exploration=True), user, session, manager, None,
        )
        assert not session.in_transaction()
    keep = change == "append"
    assert bool(response.sections) == bool(response.exploration_id) == keep
    async with sessions() as observer:
        for model in (universe_service.ExplorationSession, universe_service.ExplorationStep):
            assert bool(await observer.scalar(select(model.id))) == keep


@pytest.mark.parametrize("kind", ["connector", "jwt"])
async def test_final_recheck_does_not_hold_a_second_pool_connection(scope, sessions, kind):
    _, manager = scope
    async with sessions() as session:
        user = User(id="user", email="reader@example.invalid", password_hash="fixture")
        session.add(user)
        await session.commit()
        result = await search.global_search(
            SimpleNamespace(state=SimpleNamespace(auth_kind=kind)),
            GlobalSearchRequest(query="keyword", image_top_k=0, save_exploration=True), user, session, manager, None,
        )
        assert not session.in_transaction()
    assert bool(result.sections[0].citation) == (kind == "connector")
    assert bool(result.exploration_id) == (kind == "jwt")


@pytest.mark.parametrize("change", ["delete", "republish", "hide", "explicit", "reprocessing", "append", "alias"])
async def test_web_summary_rechecks_before_return_and_save(scope, sessions, monkeypatch, change):
    source, manager = scope
    explicit = change == "explicit"
    available = explicit or change in {"reprocessing", "append"}
    save = AsyncMock(return_value=(SimpleNamespace(id="stale"), None))
    monkeypatch.setattr(universe_service, "save_exploration", save)

    async def complete(messages):
        async with sessions.begin() as session:
            if change == "delete":
                await session.execute(update(Document).values(status=DocumentStatus.DELETING))
            elif change == "republish":
                await session.execute(update(Document).values(published_operation_id="replacement"))
            elif change == "reprocessing":
                await session.execute(update(Document).values(status=DocumentStatus.PAUSED, control_revision=2))
            elif change in {"append", "alias"}:
                session.add(Document(
                    id="new", source_id=source.id, filename="new.md", storage_path="new.md",
                    status=DocumentStatus.READY, sag_source_id="new" if change == "append" else "local",
                ))
            else:
                await session.execute(update(Source).values(hidden=True))
        return "summary [1]"

    body = GlobalSearchRequest(
        query="keyword", source_ids=[source.id] if explicit else None, image_top_k=0, save_exploration=not available,
    )
    async with sessions() as session:
        result = await search.global_search(
            SimpleNamespace(state=SimpleNamespace(auth_kind="jwt")), body, SimpleNamespace(id="user"), session,
            manager, SimpleNamespace(configured=True, complete=complete),
        )
    save.assert_not_awaited()
    assert bool(result.sections) == bool(result.summary) == available
    manager.search_many.assert_awaited_once()
