from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from mcp.shared.memory import create_connected_server_and_client_session as connect
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.core import db
from sag_api.db.base import Base
from sag_api.db.models import Document, OctxAsset, OctxInstallation, OctxRelease, OctxSourceBinding, Source
from sag_api.db.models.source_snapshot import SnapshotResource
from sag_api.enums import DocumentStatus, OctxAssetOwnership, OctxInstallationStatus, OctxReleaseOrigin
from sag_api.mcp.server import build_source_mcp, use_scope
from sag_api.services.knowledge_bundle_import import (
    _collect_replaced_sources,
    _retire_knowledge_target,
    _source_revision,
)
from sag_api.services.octx_transfer_service import _replace_import_partition


def _document(name: str, **kwargs) -> Document:
    return Document(
        id=name, source_id="source", filename=f"{name}.md", storage_path=f"{name}.md",
        status=DocumentStatus.READY, sag_source_id=name, **kwargs,
    )


@pytest_asyncio.fixture
async def sessions(tmp_path):
    # In-memory SQLite shares one connection, so a concurrent reader can roll
    # back a publication being committed by another session during retrieval.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'visibility.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as session:
            session.add(Source(
                id="source", name="Source", sag_source_config_id="old-partition",
                active_snapshot_id="version", snapshot_revision=3,
            ))
            await session.flush()
            session.add_all([_document("local"), _document("parked", is_active=False)])
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_mcp_hides_parked_documents_even_by_id(sessions, monkeypatch):
    monkeypatch.setattr(db, "SessionLocal", sessions)
    async with sessions() as session:
        source = await session.get(Source, "source")
    with use_scope(AsyncMock(), source):
        async with connect(build_source_mcp()) as client:
            await client.initialize()
            listing = await client.call_tool("list_documents", {})
            assert "local.md" in listing.content[0].text
            assert "parked" not in listing.content[0].text
            for tool in ("outline", "read"):
                result = await client.call_tool(tool, {"document_id": "parked"})
                assert result.content[0].text == "（未找到该文档）"


@pytest.mark.asyncio
async def test_knowledge_update_leaves_parked_and_retained_installation_files_to_their_owners(sessions):
    async with sessions.begin() as session:
        source = await session.get(Source, "source")
        session.add(OctxAsset(id="asset", name="Manual", ownership=OctxAssetOwnership.IMPORTED))
        await session.flush()
        release = OctxRelease(
            asset_id="asset", version="1.0.0", package_digest="sha256:" + "f" * 64,
            manifest={}, artifact_key="archive", created_by=OctxReleaseOrigin.IMPORT,
        )
        session.add(release)
        await session.flush()
        active = OctxInstallation(
            source_id=source.id, release_id=release.id, sag_source_config_id=source.sag_source_config_id,
            id_namespace="namespace", status=OctxInstallationStatus.ACTIVE,
        )
        session.add(active)
        binding = OctxSourceBinding(
            source_id=source.id, asset_id=release.asset_id, active_release_id=release.id,
            content_revision=7, released_revision=7,
        )
        session.add(binding)
        await session.flush()
        session.add(_document("imported", octx_installation_id=active.id))
        await session.flush()

        retirement, targets = await _retire_knowledge_target(session, source)
        assert retirement is None
        assert active.status == OctxInstallationStatus.RETAINED and active.retain_until is not None
        assert [target["artifact_paths"] for target in targets] == [["local.md"]]
        assert source.active_snapshot_id is None and source.snapshot_revision == 4
        assert (binding.content_revision, binding.released_revision) == (8, 7)
        source.sag_source_config_id = "new-partition"

    async with sessions() as session:
        rows = await session.execute(select(Document.id, Document.is_active))
        assert dict(rows.all()) == {"parked": False, "imported": False}
    manager = AsyncMock()
    await _collect_replaced_sources(
        [], [], sessions=sessions, retained_partition_ids=["old-partition"], engine_manager=manager,
    )
    manager.release.assert_awaited_once_with("old-partition")
    manager.get_sag_session_factory.assert_not_called()


@pytest.mark.asyncio
async def test_bundle_retirement_rolls_back_with_the_source_switch(sessions):
    async with sessions() as session:
        source = await session.get(Source, "source")
        resource, _ = await _retire_knowledge_target(session, source)
        source.sag_source_config_id = "new-partition"
        await session.flush()
        assert resource.id and resource.partition_id == "old-partition"
        await session.rollback()
        assert not await session.scalar(select(SnapshotResource))
        assert (await session.get(Source, "source")).sag_source_config_id == "old-partition"
        assert (await session.get(Document, "local")).is_active


@pytest.mark.asyncio
async def test_bundle_cleanup_rejects_foreign_resource_and_never_sweeps_a_reused_name(
    sessions, document_engine_manager,
):
    from aimlab.sag.storage import VectorRecord, partition_exists

    from sag_api.core.errors import ConflictError
    from sag_api.sag.source_version import drop_partition

    manager = document_engine_manager
    async with sessions.begin() as session:
        source = await session.get(Source, "source")
        resource, _ = await _retire_knowledge_target(session, source)
        source.sag_source_config_id = "new-partition"
        session.add(Source(id="peer", name="Other", sag_source_config_id="peer-partition"))
    retired = resource.partition_id
    vector = await manager.get_vector_store("peer-partition")
    sql = await manager.get_sag_session_factory(retired, source)
    await _collect_replaced_sources(
        [(resource.id, "peer", retired)], [], sessions=sessions, retained_partition_ids=[], engine_manager=manager,
    )
    assert await partition_exists(sql, retired)

    # The service died after the engine committed its receipt. A later writer
    # can have created vectors even before a new relational owner is visible.
    await drop_partition(manager, source, retired, resource_id=resource.id)
    record = VectorRecord("new", {"data_source_id": retired}, {"content_vector": [0.25, 0.75]})
    assert (await vector.upsert("source_chunks", [record])).success_count == 1
    await drop_partition(manager, source, retired, resource_id=resource.id)
    assert await vector.get_many("source_chunks", ["new"])
    await manager.provision(retired, source)
    with pytest.raises(ConflictError, match="已删除分区再次被使用"):
        await drop_partition(manager, source, retired, resource_id=resource.id)
    assert await partition_exists(sql, retired)
    assert await vector.get_many("source_chunks", ["new"])


@pytest.mark.asyncio
async def test_octx_update_retires_only_live_partition_in_same_transaction(sessions):
    async with sessions() as session:
        source = await session.get(Source, "source")
        before = _source_revision(source)
        source.snapshot_revision += 1
        assert _source_revision(source) != before
        await session.rollback()
        source = await session.get(Source, "source")
        await _replace_import_partition(session, source, "new-partition")
        await session.flush()
        resource = (await session.scalars(select(SnapshotResource))).one()
        assert resource.partition_id == "old-partition"
        assert list(resource.documents.values()) == ["local"]
        assert source.active_snapshot_id is None and source.snapshot_revision == 4
        assert not (await session.get(Document, "local")).is_active
        await session.rollback()

    async with sessions() as session:
        source = await session.get(Source, "source")
        assert source.sag_source_config_id == "old-partition"
        assert source.active_snapshot_id == "version" and source.snapshot_revision == 3
        assert (await session.get(Document, "local")).is_active
        assert await session.scalar(select(SnapshotResource)) is None
