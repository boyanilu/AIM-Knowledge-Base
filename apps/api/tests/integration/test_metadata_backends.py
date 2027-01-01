"""Exercise an explicitly supplied, disposable metadata database on loopback."""

import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from sag_api.api.v1.activity import list_activity
from sag_api.core import db
from sag_api.core.config import Settings
from sag_api.core.errors import ConflictError
from sag_api.db.models import Document, ExplorationSession, ExplorationStep, Job, Source, UniverseOverview, User
from sag_api.db.models.job import job_payload_matches
from sag_api.db.models.pcd import PcdIndex
from sag_api.enums import DocumentStatus, JobType
from sag_api.parsing.pcd import Condition, Layer, Sheet
from sag_api.sag.config_builder import build_metadata_config, create_metadata_engine
from sag_api.schemas.pcd import PcdSearchRequest
from sag_api.services import pcd_service
from sag_api.services.document_service import list_documents
from sag_api.services.source_snapshots import list_snapshots
from sag_api.services.universe_service import list_explorations

pytestmark = pytest.mark.skipif("SAG_E2E_METADATA_URL" not in os.environ, reason="requires disposable metadata service")


@pytest.fixture
async def metadata_pool(monkeypatch):
    settings = Settings(_env_file=None, database_url=os.environ["SAG_E2E_METADATA_URL"])
    assert build_metadata_config(settings).host == "127.0.0.1"
    pool = create_metadata_engine(settings)
    monkeypatch.setattr(db, "engine", pool)
    try:
        yield pool
    finally:
        await pool.dispose()


async def test_upgrade_populated_table_twice(metadata_pool, monkeypatch):
    table = f"aim_upgrade_{uuid4().hex[:12]}"
    legacy = {
        "prompt_preview": db._COLUMN_UPGRADES["messages"]["prompt_preview"],
        "is_active": db._COLUMN_UPGRADES["documents"]["is_active"],
        "hidden": db._COLUMN_UPGRADES["sources"]["hidden"],
    }
    monkeypatch.setattr(db, "_COLUMN_UPGRADES", {table: legacy})
    async with metadata_pool.begin() as conn:
        await conn.exec_driver_sql(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    try:
        async with metadata_pool.begin() as conn:
            await conn.exec_driver_sql(f"INSERT INTO {table} (id) VALUES (1)")
        await db._ensure_columns()
        await db._ensure_columns()
        async with metadata_pool.begin() as conn:
            result = await conn.exec_driver_sql(f"SELECT prompt_preview, is_active, hidden FROM {table}")
            assert result.one() == ("", True, False)
    finally:
        async with metadata_pool.begin() as conn:
            await conn.exec_driver_sql(f"DROP TABLE {table}")


async def test_metadata_roundtrip_and_transaction_guards(metadata_pool):
    sessions = db.session_factory(metadata_pool)
    token = uuid4().hex
    body = "压气机叶片 🔧\n" * 10000
    # These are page/graph coordinates, including adjacent representable doubles.
    bounds = {"x": [0.30000000000000004, 1.0000000000000002, 48.12345678901234], "y": -1.2345678901234567}
    config = {"说明": body, "enabled": False, "ranges": [[], {"start": 0}]}
    payload = {
        "restore_targets": [{"source_config_id": token}],
        "target_document_id": token,
        "control_revision": 123,
        "pause_requested": False,
    }
    when = datetime(2026, 8, 1, 12, 14, 16, 123456, tzinfo=UTC)
    await db.init_db()
    await db.init_db()
    async with sessions.begin() as session:
        user = User(email=f"{token}@example.invalid", password_hash="DISABLED", is_active=False)
        session.add(user)
        await session.flush()
        overview = UniverseOverview(user_id=user.id, bounds=bounds)
        session.add(overview)
        source = Source(name=f"工艺 🔧 {token}", description=body, config=config, sag_source_config_id=token)
        session.add(source)
        await session.flush()
        assert source.created_at.tzinfo == UTC
        job = Job(type=JobType.DELETE_DOCUMENT, source_id=source.id, payload=payload, started_at=when)
        session.add(job)
        filenames = [f"{i}-{'待索引' * 30}.md" for i in range(6)]
        for name in filenames:
            session.add(Document(
                source_id=source.id, filename=name, storage_path=name, status=DocumentStatus.PAUSED,
                sag_source_id=uuid4().hex, control_revision=1, published_operation_id=token,
                processing_stage="image_indexing",
            ))
        session.add(Document(source_id=source.id, filename="other.md", storage_path="other"))
        archived = Document(
            id=token, source_id=source.id, filename="old.md", storage_path="archived", error=body,
            control_revision=0, is_active=False, created_at=when,
        )
        session.add(archived)

    async with sessions() as session:
        old = await session.get(Document, token)
        assert old.created_at == when and old.control_revision == 0 and not old.is_active
        assert old.error == body and old.updated_at.tzinfo == UTC
        inventory = await list_snapshots(session, source.id)
        assert set(inventory.incomplete_image_documents.split("、")) == set(filenames)

    async with sessions() as session:
        record = await session.scalar(select(Source).where(
            Source.id == source.id, Source.is_deleting.is_(False), Source.hidden.is_(False),
        ))
        assert (await session.get(UniverseOverview, overview.id)).bounds == bounds
        assert record is not None and record.config == config and record.description == body
        assert record.name == source.name
        assert await session.scalar(select(Source.is_deleting).where(Source.id == source.id)) is False
        saved = await session.scalar(select(Job).where(
            Job.id == job.id,
            Job.payload["restore_targets"][0]["source_config_id"].as_string() == token,
            Job.payload["control_revision"].as_integer() == 123,
            Job.payload["pause_requested"].as_boolean().is_not(True),
            Job.payload["superseded_by_job_id"].as_string().is_(None),
            job_payload_matches(session, payload),
        ))
        assert saved is not None and saved.started_at == when and saved.payload == payload
        stale = update(Job).where(Job.id == job.id, job_payload_matches(session, {**payload, "old": True}))
        assert (await session.execute(stale.values(attempts=1))).rowcount == 0
        matched = update(Job).where(Job.id == job.id, job_payload_matches(session, payload))
        assert (await session.execute(matched.values(attempts=2))).rowcount == 1
        await session.rollback()

    async with sessions.begin() as session:
        assert (await session.get(Job, job.id)).attempts == 0
        async with session.begin_nested():
            await session.execute(update(Job).where(Job.id == job.id).values(attempts=3))
    async with sessions() as session:
        assert (await session.get(Job, job.id)).attempts == 3
    async with sessions.begin() as session:
        await session.execute(delete(User).where(User.id == user.id))
        await session.execute(delete(Source).where(Source.id == source.id))
    async with sessions() as session:
        assert await session.get(Job, job.id) is None


async def test_activity_and_documents_break_timestamp_ties_before_limiting(metadata_pool):
    await db.init_db()
    async with db.session_factory(metadata_pool)() as session:
        source = Source(name="Batch upload", sag_source_config_id=uuid4().hex)
        session.add(source)
        await session.flush()
        prefix = uuid4().hex[:31]
        for suffix in "bdcfe":
            session.add(Document(
                id=prefix + suffix, source_id=source.id, filename=suffix, storage_path=suffix,
                created_at=datetime(2026, 1, 1 if suffix == "f" else 2, tzinfo=UTC),
                is_active=suffix != "e",
            ))
        await session.flush()
        rows = await list_documents(session, source.id)
        assert [row.filename for row in rows] == ["d", "c", "b", "f"]
        recent = await list_activity(limit=2, source_ids=[source.id], session=session)
        assert [item["id"] for item in recent] == [row.id for row in rows[:2]]


async def test_exploration_list_counts_steps_without_grouping_json(metadata_pool):
    await db.init_db()
    async with db.session_factory(metadata_pool)() as session:
        user = User(email=f"{uuid4().hex}@example.invalid", password_hash="DISABLED", is_active=False)
        session.add(user)
        await session.flush()
        older = ExplorationSession(user_id=user.id, updated_at=datetime(2025, 1, 1, tzinfo=UTC))
        newer = ExplorationSession(
            user_id=user.id, source_ids=["s1", "s2"], updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        session.add_all([older, newer])
        await session.flush()
        session.add_all([ExplorationStep(session_id=newer.id, query=q) for q in ("first", "second")])
        await session.flush()

        rows = await list_explorations(session, user.id)
        assert rows == [(newer, 2), (older, 0)]
        assert await list_explorations(session, user.id, limit=1) == [(newer, 2)]
        assert await list_explorations(session, uuid4().hex) == []


async def test_pcd_publication_inventory_validates_counts_and_grouped_pages(metadata_pool, monkeypatch):
    await db.init_db()
    async with db.session_factory(metadata_pool)() as session:
        source = Source(name="PCD", sag_source_config_id=uuid4().hex)
        session.add(source)
        await session.flush()
        doc = Document(
            source_id=source.id, filename="pcd.pdf", storage_path="pcd.pdf",
            status=DocumentStatus.READY, sag_source_id=uuid4().hex, published_operation_id=uuid4().hex,
        )
        session.add(doc)
        await session.flush()
        sheet = Sheet(
            "abc", method="text", code="PCD-1-A", incomplete=True, rejected_rows=[2],
            rows=[Condition(1, (Layer("A", 1400), Layer("B", 1500)), 2900, "A/B", None, False)],
        )
        index = await pcd_service.replace_pcd_index(session, source, doc, sheet)
        query = PcdSearchRequest(source_ids=[source.id], group_by="material", page_size=1)
        page = await pcd_service.search_pcd(session, query)
        assert (page.indexed_documents, page.incomplete_documents, page.issues[0].rejected_rows) == (1, 1, [2])
        assert (page.result_count, page.next_offset, page.hits[0].value) == (2, 1, "A")

        read_page = pcd_service._parameter_page

        async def change_before_page(*args):
            await session.execute(update(PcdIndex).where(PcdIndex.id == index).values(incomplete=False))
            return await read_page(*args)

        monkeypatch.setattr(pcd_service, "_parameter_page", change_before_page)
        with pytest.raises(ConflictError) as changed:
            await pcd_service.search_pcd(session, query)
        assert changed.value.retryable
