"""Check native and package recipes in the same relational page."""

import pytest
from aimlab.sag.db.models import SourceChunk
from aimlab.sag.db.schema import create_missing_relation_tables
from aimlab.sag.storage import BulkResult
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.sag.octx_vector_rebuilder import rebuild_vectors
from sag_api.sag.vector_reset import _CheckedEmbedding


class Embedding:
    def __init__(self):
        self.calls = []

    async def batch_generate(self, texts):
        self.calls.append(texts)
        return [[float(len(self.calls)), float(index)] for index in range(len(texts))]


class Vectors:
    def __init__(self):
        self.rows = {}

    async def upsert(self, name, records):
        assert name == "source_chunks"
        self.rows.update({row.id: row for row in records})
        return BulkResult(succeeded_ids=tuple(row.id for row in records))

    insert_many = upsert

    async def get_many(self, _name, ids):
        return [self.rows[key] for key in ids if key in self.rows]

    async def publish(self, collections):
        assert collections == ("source_chunks",)


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        await create_missing_relation_tables(engine, "normal")
        factory = async_sessionmaker(engine)
        async with factory.begin() as session:
            for key, heading, body, metadata in (
                ("a", None, "Body", None),
                ("b", "Title", "", None),
                ("c", "Legacy", None, None),
                ("d", None, "Import", {"octx": {"record_id": "external"}}),
            ):
                session.add(
                    SourceChunk(
                        id=key,
                        data_source_id="scope",
                        source_id=key,
                        source_type="ARTICLE",
                        heading=heading,
                        content=body,
                        extra_data=metadata,
                    )
                )
        yield factory
    finally:
        await engine.dispose()


async def test_rebuild_mixed_headings_only_embeds_needed_inputs(sessions):
    embedding, vectors = Embedding(), Vectors()
    checkpoint = {}
    counts = await rebuild_vectors(
        "scope",
        checkpoint,
        document_ids=["a", "b", "c", "d"],
        session_factory=sessions,
        embedding_client=embedding,
        vector_store=vectors,
    )
    assert counts["chunks"] == 4
    assert checkpoint["source_chunk"] == "d"
    assert embedding.calls == [["Body", "", "Legacy", "Import"], ["Title", "Legacy"]]
    assert vectors.rows["a"].vectors["heading_vector"] == vectors.rows["a"].vectors["content_vector"]
    assert vectors.rows["b"].vectors["heading_vector"] == [2.0, 0.0]
    assert vectors.rows["d"].vectors["heading_vector"] == vectors.rows["d"].vectors["content_vector"]


@pytest.mark.parametrize("bad", [[0.0, 0.0], [1.0, float("nan")], [float("inf"), 0.0], [1.0], [1e-40, 0.0]])
async def test_raw_embedding_and_snapshot_reuse_validate_before_writing(sessions, bad):
    class InvalidEmbedding:
        async def batch_generate(self, texts):
            return [bad] * len(texts)

    vectors = Vectors()
    options = dict(
        document_ids=["a"], session_factory=sessions, vector_store=vectors,
        local_embedding_identity={"dimensions": 2},
    )
    with pytest.raises(ValueError, match="cosine vector"):
        await rebuild_vectors("scope", {}, embedding_client=InvalidEmbedding(), **options)
    assert not vectors.rows

    async def read(role, records):
        return [None if role == "chunk.heading" else bad for _ in records]

    embedding = Embedding()
    await rebuild_vectors("scope", {}, embedding_client=embedding, native_vectors=read, **options)
    assert embedding.calls == [["Body"]]
    assert vectors.rows["a"].vectors == {"content_vector": [1.0, 0.0]}


async def test_snapshot_keeps_the_original_missing_heading_without_embedding(sessions):
    embedding, vectors = Embedding(), Vectors()
    roles = []

    async def read(role, records):
        roles.append(role)
        assert [record.id for record in records] == ["a"]
        return [None] if role == "chunk.heading" else [[0.25, 0.75]]

    await rebuild_vectors(
        "scope",
        {},
        document_ids=["a"],
        session_factory=sessions,
        embedding_client=embedding,
        vector_store=vectors,
        native_vectors=read,
    )
    assert roles == ["chunk.content", "chunk.heading"]
    assert not embedding.calls
    assert vectors.rows["a"].vectors == {"content_vector": [0.25, 0.75]}


async def test_bundle_resume_checks_every_acknowledged_vector(sessions):
    embedding, vectors = Embedding(), Vectors()
    checkpoint = {}

    async def run():
        return await rebuild_vectors(
            "scope", checkpoint, session_factory=sessions, embedding_client=embedding, vector_store=vectors,
            local_embedding_identity={"dimensions": 2}, verify_checkpoint=True,
        )

    assert (await run())["chunks"] == 4
    assert embedding.calls
    embedding.calls.clear()
    assert (await run())["chunks"] == 4
    assert not embedding.calls
    vectors.rows["a"].vectors["content_vector"] = [0.0, 0.0]
    assert (await run())["chunks"] == 4
    assert vectors.rows["a"].vectors["content_vector"] != [0.0, 0.0]


async def test_embedding_reset_rejects_zero_vectors_before_writing(sessions):
    class ZeroEmbedding:
        async def batch_generate(self, texts):
            return [[0.0, 0.0] for _ in texts]

    vectors = Vectors()
    with pytest.raises(ValueError, match="vector"):
        await rebuild_vectors(
            "scope",
            {},
            document_ids=["a"],
            session_factory=sessions,
            embedding_client=_CheckedEmbedding(ZeroEmbedding(), 2),
            vector_store=vectors,
        )
    assert not vectors.rows
