from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.db.base import Base
from sag_api.db.models import Agent, AgentBinding, Source
from sag_api.enums import BindingTargetType
from sag_api.schemas.source import SourceOut, SourceUpdate
from sag_api.services.agent_domain import resolve_sources
from sag_api.services.source_service import (
    list_mcp_scope_sources,
    search_source_candidates,
    update_source,
)


@pytest.mark.asyncio
async def test_hidden_sources_excluded_from_default_search_and_chat_but_allowed_explicitly(
    tmp_path: Path,
):
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'hidden.db'}")
    async with db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(db, expire_on_commit=False)

    try:
        async with session_factory() as session:
            visible = Source(
                id="src-visible",
                name="Visible KB",
                sag_source_config_id="cfg-visible",
                chunk_count=5,
            )
            hidden = Source(
                id="src-hidden",
                name="Hidden KB",
                sag_source_config_id="cfg-hidden",
                chunk_count=10,
            )
            default_agent = Agent(name="Default", avatar="A", is_default=True, persona={})
            session.add_all([visible, hidden, default_agent])
            await session.commit()

            assert SourceOut.model_validate(hidden).hidden is False

            updated = await update_source(session, hidden.id, SourceUpdate(hidden=True))
            assert updated.hidden is True
            assert SourceOut.model_validate(updated).hidden is True

            # Default global search excludes hidden sources.
            default_candidates = await search_source_candidates(session)
            assert [s.id for s in default_candidates] == ["src-visible"]

            # Explicit @ source_ids still allows querying a hidden source.
            explicit_candidates = await search_source_candidates(session, ["src-hidden"])
            assert [s.id for s in explicit_candidates] == ["src-hidden"]

            # Default chat agent excludes hidden sources.
            chat_default = await resolve_sources(session, default_agent)
            assert [s.id for s in chat_default] == ["src-visible"]

            # Explicit @ scope in chat still allows querying a hidden source.
            chat_explicit = await resolve_sources(session, default_agent, ["src-hidden"])
            assert [s.id for s in chat_explicit] == ["src-hidden"]

            # Unhiding restores inclusion in default search and chat.
            restored = await update_source(session, hidden.id, SourceUpdate(hidden=False))
            assert restored.hidden is False
            assert {s.id for s in await search_source_candidates(session)} == {"src-visible", "src-hidden"}
            assert {s.id for s in await resolve_sources(session, default_agent)} == {"src-visible", "src-hidden"}
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_hidden_sources_excluded_from_agent_bindings_and_mcp_default_scope(
    tmp_path: Path,
):
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'hidden-bindings.db'}")
    async with db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(db, expire_on_commit=False)

    try:
        async with session_factory() as session:
            visible = Source(
                id="src-visible",
                name="Visible KB",
                sag_source_config_id="cfg-visible",
                chunk_count=5,
            )
            hidden = Source(
                id="src-hidden",
                name="Hidden KB",
                sag_source_config_id="cfg-hidden",
                chunk_count=10,
                hidden=True,
            )
            bound_agent = Agent(name="Bound", avatar="B", persona={})
            session.add_all([visible, hidden, bound_agent])
            await session.flush()
            session.add_all(
                [
                    AgentBinding(
                        agent_id=bound_agent.id,
                        target_type=BindingTargetType.SOURCE,
                        target_id=visible.id,
                        config={},
                    ),
                    AgentBinding(
                        agent_id=bound_agent.id,
                        target_type=BindingTargetType.SOURCE,
                        target_id=hidden.id,
                        config={},
                    ),
                ]
            )
            await session.commit()

            # A persistent binding is configuration, not this message's explicit
            # @ scope, so hiding a source also stops it answering in agent chat.
            assert [s.id for s in await resolve_sources(session, bound_agent)] == ["src-visible"]

            # The user can still reach it by naming it explicitly for this turn.
            assert [s.id for s in await resolve_sources(session, bound_agent, ["src-hidden"])] == ["src-hidden"]

            # MCP's all-sources scope behaves like default search and default chat.
            assert [s.id for s in await list_mcp_scope_sources(session)] == ["src-visible"]

            # An explicit MCP `source_id` behaves like @ and still resolves it.
            assert [s.id for s in await list_mcp_scope_sources(session, "src-hidden")] == ["src-hidden"]
    finally:
        await db.dispose()
