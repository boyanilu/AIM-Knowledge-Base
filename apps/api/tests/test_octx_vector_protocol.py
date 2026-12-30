from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from octx import create_octx, open_octx, validate_octx

from sag_api.sag.octx_vector_protocol import (
    configured_embedding_identity,
    input_sha256,
    render_role_input,
    write_existing_vector_payload,
)
from sag_api.sag.octx_vector_reuse import (
    ArrowVectorReuseReader,
    get_reused_vector,
    prepare_vector_reuse,
)


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def _transport_only_vector_package(tmp_path: Path) -> Path:
    import pyarrow as pa
    import pyarrow.ipc as ipc

    document_id = "019c1234-5678-7abc-8def-0123456789ab"
    chunk_id = "019c2222-2222-7222-8222-222222222222"
    source = tmp_path / "transport-source"
    source.mkdir()
    (source / "guide.md").write_text(
        f"---\ntype: Reference\ntitle: Guide\noctx:\n  document_id: {document_id}\n---\n# Guide\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "transport-workspace"
    create_octx(workspace, source=source, name="Transport vectors", output=tmp_path / "transport-base.octx")
    _write_jsonl(
        workspace / "data/chunks.jsonl",
        [{"id": chunk_id, "document_id": document_id, "ordinal": 0, "heading": "Head", "text": "Body"}],
    )
    _write_jsonl(workspace / "data/events.jsonl", [])
    _write_jsonl(workspace / "data/entities.jsonl", [])
    _write_jsonl(workspace / "relations/chunk-events.jsonl", [])
    _write_jsonl(workspace / "relations/event-entities.jsonl", [])
    vectors = workspace / "vectors"
    vectors.mkdir()
    profile = {
        "role": "chunk.content",
        "reuse_policy": "rebuild_required",
        "dimensions": 3,
        "dtype": "float32",
        "coverage": "complete",
        "recipe_id": "sag.chunk-content/1",
        "recipe": {
            "fields": ["heading", "text"],
            "separator": "\n\n",
            "encoding": "UTF-8",
            "unicode_normalization": "NFC",
            "newline": "LF",
            "null_as": "",
            "trim": False,
        },
        "input_hash_algorithm": "sha256",
    }
    (vectors / "profiles.json").write_text(json.dumps({"profiles": [profile]}) + "\n", encoding="utf-8")
    schema = pa.schema(
        [
            pa.field("record_id", pa.string(), nullable=False),
            pa.field("input_sha256", pa.string(), nullable=False),
            pa.field("vector", pa.list_(pa.float32(), 3), nullable=False),
        ]
    )
    table = pa.Table.from_arrays(
        [
            pa.array([chunk_id]),
            pa.array([input_sha256("Head\n\nBody")]),
            pa.array([[0.1, 0.2, 0.3]], type=pa.list_(pa.float32(), 3)),
        ],
        schema=schema,
    )
    with pa.OSFile(str(vectors / "chunk_content.arrow"), "wb") as output:
        with ipc.new_file(output, schema) as writer:
            writer.write_table(table)
    return create_octx(
        workspace,
        version="1.1.0",
        output=tmp_path / "transport-only.octx",
        capabilities={"sag-structured": "0.1", "vectors": "0.1"},
    ).output


def test_role_input_is_canonical_across_unicode_and_newlines() -> None:
    record = {"heading": "Cafe\u0301\r\nTitle", "text": "Body\rLine"}

    rendered = render_role_input("chunk.content", record)

    assert render_role_input("chunk.heading", record) == "Café\nTitle"
    assert rendered == "Body\nLine"
    assert input_sha256(rendered) == input_sha256("Body\nLine")


def test_configured_embedding_identity_uses_the_effective_dimension_and_vl_protocol() -> None:
    """身份取配置的生效维度，并只给 Qwen3 VL 标记 DashScope 协议。

    引擎资源对象（LimitedEmbeddingAdapter）不暴露模型与维度，身份只能来自配置。
    若默认配置下取不到维度，复制/迁移导入就永远无法复用向量（每个角色都要重新
    调用 embedding 接口），这正是修复前的行为。0.13.0 起 schema 维度恒有值
    （未配置时默认 1024），所以「向量空间未知」这个状态已不存在。
    """
    from sag_api.core.config import Settings

    default = configured_embedding_identity(Settings(_env_file=None))
    assert default is not None
    assert default["dimensions"] == 1024
    assert default["provider"] == "openai-compatible"

    vl = configured_embedding_identity(
        SimpleNamespace(
            embedding_model="qwen3-vl-embedding",
            effective_embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            embedding_dimensions=1024,
        )
    )
    assert vl is not None
    assert vl["provider"] == "dashscope"

    explicit = configured_embedding_identity(
        SimpleNamespace(
            embedding_model="test/embedding",
            effective_embedding_base_url="https://embedding.invalid/v1",
            embedding_dimensions=3,
        )
    )
    assert explicit["dimensions"] == 3


def test_exchange_role_hash_requires_identical_native_and_restored_inputs():
    from aimlab.sag.pipeline import chunk_embedding_inputs

    from sag_api.sag.octx_vector_protocol import RECIPE_IDS, exchange_input_hash, vector_profile_from_identity
    from sag_api.sag.octx_vector_reuse import assess_vector_profiles

    identity = _compatible_identity(3)
    record = {"heading": "Intro", "text": "Body"}
    assert RECIPE_IDS["chunk.content"].startswith(identity["input_version"])
    for role, text in zip(("chunk.heading", "chunk.content"), chunk_embedding_inputs("Intro", "Body"), strict=True):
        assert exchange_input_hash(role, record, identity=identity, original_input=text) == input_sha256(text)
    assert exchange_input_hash("chunk.content", record, identity=identity, original_input="Intro\n\nBody") is None
    old = vector_profile_from_identity("chunk.content", identity, 3)
    old["recipe_id"] = "sag.chunk-content/1"
    assert not assess_vector_profiles([old], local_identity=identity).compatible_roles
    clipped = {**identity, "input_max_tokens": 2}
    assert exchange_input_hash("chunk.content", {"text": "abcdefghijklmno"}, identity=clipped) is None
    assert exchange_input_hash("event.content", {"title": "Title", "content": "a" * 501}, identity=identity) is None
    assert exchange_input_hash("event.title", {"title": "t" * 256}, identity=identity) is None
    assert exchange_input_hash("event_entity.relation", {}, identity=identity) is None
    assert exchange_input_hash("chunk.heading", {"heading": "A\r\nB"}, identity=identity) is None


def test_configured_embedding_identity_stays_conservative_without_any_dimension() -> None:
    """连兼容字段都没有的桩对象仍返回 None：拿不到维度就不声称认识向量空间。"""
    unknown = SimpleNamespace(
        embedding_model="test/embedding",
        effective_embedding_base_url="https://embedding.invalid/v1",
        embedding_dimensions=None,
    )

    assert configured_embedding_identity(unknown) is None


def test_new_empty_source_promotes_to_known_on_first_vector_write() -> None:
    from sag_api.core.config import Settings
    from sag_api.sag.octx_vector_protocol import (
        apply_vector_identity_record,
        initialize_vector_identity_state,
    )

    identity = configured_embedding_identity(Settings(_env_file=None))
    assert identity is not None
    source = SimpleNamespace(
        config=initialize_vector_identity_state({"engine": {"language": "zh"}})
    )

    assert apply_vector_identity_record(source, identity) is True
    assert source.config["octx_vector_identity_state"] == "known"
    assert source.config["octx_vector_identity"] == identity
    assert source.config["engine"] == {"language": "zh"}


def test_legacy_unknown_source_never_promotes_from_document_observations() -> None:
    from sag_api.core.config import Settings
    from sag_api.sag.octx_vector_protocol import apply_vector_identity_record

    identity = configured_embedding_identity(Settings(_env_file=None))
    source = SimpleNamespace(config={})

    assert apply_vector_identity_record(source, identity) is True
    assert source.config == {"octx_vector_identity_state": "mixed"}
    assert apply_vector_identity_record(source, identity) is False
    assert source.config == {"octx_vector_identity_state": "mixed"}


def test_document_identities_recover_mixed_source_after_full_reprocess() -> None:
    """A legacy source becomes reusable only after every active document is known."""
    from sag_api.core.config import Settings
    from sag_api.sag.octx_vector_protocol import (
        reconcile_vector_identity_records,
        vector_profile_from_identity,
    )

    identity = configured_embedding_identity(Settings(_env_file=None))
    assert identity is not None
    source = SimpleNamespace(
        config={
            "engine": {"language": "zh"},
            "octx_vector_identity_state": "mixed",
        }
    )

    assert reconcile_vector_identity_records(source, [identity, None]) is False
    assert source.config["octx_vector_identity_state"] == "mixed"
    assert "octx_vector_identity" not in source.config

    assert reconcile_vector_identity_records(source, [identity, identity]) is True
    assert source.config["octx_vector_identity_state"] == "known"
    assert source.config["octx_vector_identity"] == identity
    assert source.config["engine"] == {"language": "zh"}

    profile = vector_profile_from_identity(
        "chunk.content",
        source.config["octx_vector_identity"],
        int(identity["dimensions"]),
    )
    assert profile.get("reuse_policy", "compatible") == "compatible"
    assert profile["model"] == identity["model"]
    assert profile["model_fingerprint"] == identity["model_fingerprint"]
    assert profile["fingerprint"]


@pytest.mark.asyncio
async def test_persisted_document_identities_recover_legacy_source_after_all_documents_reprocess() -> None:
    """Persisting only one refreshed document must not make legacy siblings reusable."""
    from sag_api.core.config import Settings
    from sag_api.core.db import SessionLocal, init_db
    from sag_api.db.models import Document, Source
    from sag_api.enums import DocumentStatus
    from sag_api.sag.document_vector_identity import record_document_vector_identity

    await init_db()
    identity = configured_embedding_identity(Settings(_env_file=None))
    assert identity is not None
    async with SessionLocal() as session:
        source = Source(
            name=f"legacy-vector-source-{uuid.uuid4().hex}",
            sag_source_config_id=f"legacy-vector-config-{uuid.uuid4().hex}"[:64],
            config={"octx_vector_identity_state": "mixed"},
        )
        session.add(source)
        await session.flush()
        first = Document(
            source_id=source.id,
            filename="first.md",
            content_type="text/markdown",
            size_bytes=1,
            storage_path="/tmp/first.md",
            status=DocumentStatus.READY,
            sag_source_id="first-published-input",
            control_revision=1,
        )
        second = Document(
            source_id=source.id,
            filename="second.md",
            content_type="text/markdown",
            size_bytes=1,
            storage_path="/tmp/second.md",
            status=DocumentStatus.READY,
            sag_source_id="second-published-input",
            control_revision=1,
        )
        session.add_all([first, second])
        await session.flush()

        await record_document_vector_identity(session, source, first, identity)
        assert first.vector_identity == identity
        assert source.config == {"octx_vector_identity_state": "mixed"}

        await record_document_vector_identity(session, source, second, identity)
        assert second.vector_identity == identity
        assert source.config["octx_vector_identity_state"] == "known"
        assert source.config["octx_vector_identity"] == identity

        await session.delete(source)
        await session.commit()


def test_vector_identity_record_survives_an_unchanged_configuration() -> None:
    from sag_api.core.config import Settings
    from sag_api.sag.octx_vector_protocol import apply_vector_identity_record

    identity = configured_embedding_identity(Settings(_env_file=None))
    source = SimpleNamespace(
        config={"octx_vector_identity": identity, "engine": {"language": "zh"}}
    )

    assert apply_vector_identity_record(source, identity) is True
    assert source.config == {
        "octx_vector_identity_state": "known",
        "octx_vector_identity": identity,
        "engine": {"language": "zh"},
    }
    assert apply_vector_identity_record(source, identity) is False


def test_vector_identity_record_becomes_durably_mixed_when_configuration_changed() -> None:
    """记录与当前身份不同，说明该来源下的向量可能来自另一种空间。

    此时必须清除记录，让导出回退到 ``rebuild_required``，而不是拿新配置冒充
    旧向量的身份（那会导致下游静默复用错向量空间的向量）。
    """
    from sag_api.core.config import Settings
    from sag_api.sag.octx_vector_protocol import apply_vector_identity_record

    previous = configured_embedding_identity(
        Settings(_env_file=None, embedding_model="old/model-v1", embedding_dimensions=1024)
    )
    current = configured_embedding_identity(
        Settings(_env_file=None, embedding_model="new/model-v2", embedding_dimensions=1024)
    )
    assert previous != current, "同维度但不同模型必须产生不同身份"

    source = SimpleNamespace(
        config={
            "octx_vector_identity_state": "known",
            "octx_vector_identity": previous,
        }
    )
    assert apply_vector_identity_record(source, current) is True
    assert source.config == {"octx_vector_identity_state": "mixed"}
    assert apply_vector_identity_record(source, current) is False
    assert source.config == {"octx_vector_identity_state": "mixed"}


def test_complete_partition_replacement_overwrites_mixed_or_stale_identity() -> None:
    from sag_api.core.config import Settings
    from sag_api.sag.octx_vector_protocol import replace_vector_identity_record

    identity = configured_embedding_identity(
        Settings(_env_file=None, embedding_model="new/model")
    )
    source = SimpleNamespace(
        config={
            "octx": {"asset_id": "asset-1"},
            "octx_vector_identity_state": "mixed",
        }
    )

    assert replace_vector_identity_record(source, identity) is True
    assert source.config["octx_vector_identity_state"] == "known"
    assert source.config["octx_vector_identity"] == identity
    assert source.config["octx"] == {"asset_id": "asset-1"}


def test_embedding_identity_ignores_service_endpoints_and_model_prefix_case_while_preserving_exact_model() -> None:
    from sag_api.sag.octx_vector_protocol import (
        apply_vector_identity_record,
        embedding_identity,
        reconcile_vector_identity_records,
    )

    first = SimpleNamespace(model="Qwen/Qwen3-Embedding-4B", base_url="https://one.invalid/v1", dimensions=3)
    second = SimpleNamespace(model="qwen3-embedding-4b", base_url="https://two.invalid/v1", dimensions=3)

    first_identity = embedding_identity(first)
    second_identity = embedding_identity(second)

    assert first_identity is not None and second_identity is not None
    assert first_identity["model"] == "Qwen/Qwen3-Embedding-4B"
    assert second_identity["model"] == "qwen3-embedding-4b"
    assert first_identity["model_fingerprint"] == second_identity["model_fingerprint"]
    assert "base_url" not in first_identity

    source = SimpleNamespace(config={"octx_vector_identity_state": "empty"})
    assert apply_vector_identity_record(source, first_identity) is True
    assert source.config["octx_vector_identity"]["model"] == "Qwen/Qwen3-Embedding-4B"
    assert apply_vector_identity_record(source, second_identity) is False
    assert source.config["octx_vector_identity_state"] == "known"
    assert source.config["octx_vector_identity"]["model"] == "Qwen/Qwen3-Embedding-4B"

    reconciled = SimpleNamespace(config={"octx_vector_identity_state": "mixed"})
    assert reconcile_vector_identity_records(reconciled, [first_identity, second_identity]) is True
    assert reconciled.config["octx_vector_identity_state"] == "known"
    assert reconciled.config["octx_vector_identity"]["model"] == "Qwen/Qwen3-Embedding-4B"


async def test_prepare_vector_reuse_ignores_url_and_model_prefix_case_across_legacy_packages(
    tmp_path: Path,
) -> None:
    from sag_api.sag.octx_importer import build_structured_plan
    from sag_api.sag.octx_vector_protocol import (
        configured_embedding_identity,
        vector_profile_from_identity,
    )

    chunk_id = "019c2222-2222-7222-8222-222222222222"
    legacy_exported_identity = {
        "provider": "dashscope",
        "model": "Qwen/Qwen3-VL-Embedding",
        "dimensions": 3,
        "model_fingerprint": "sag-config:sha256:legacy-url-bound-fingerprint",
        "dtype": "float32",
        "normalized": False,
    }
    profile = vector_profile_from_identity("chunk.content", legacy_exported_identity, 3)
    assert profile["model"] == "Qwen/Qwen3-VL-Embedding"
    package = _compatible_reuse_package(
        tmp_path,
        name="cross-endpoint-prefix-case",
        profiles=[profile],
        arrow_rows={"chunk.content": [(chunk_id, [0.1, 0.2, 0.3])]},
    )
    plan_path = tmp_path / "cross-endpoint-plan.sqlite3"
    build_structured_plan(package, plan_path, str(uuid.uuid4()))

    class RuntimeAdapter:
        async def batch_generate(self, texts):  # pragma: no cover
            raise AssertionError("reuse must not call the embedding provider")

    local_identity = configured_embedding_identity(
        SimpleNamespace(
            embedding_model="openai/qwen3-vl-embedding",
            effective_embedding_base_url="https://relay.example.invalid/v1",
            embedding_dimensions=3,
        )
    )
    assert local_identity is not None
    assert local_identity["model"] == "openai/qwen3-vl-embedding"
    assert prepare_vector_reuse(
        package, plan_path, RuntimeAdapter(), local_identity=local_identity
    ) == {"chunk.content"}

    wrong_dim_identity = {**local_identity, "dimensions": 4}
    assert prepare_vector_reuse(
        package, plan_path, RuntimeAdapter(), local_identity=wrong_dim_identity
    ) == set()


def test_malformed_stored_identity_falls_back_to_rebuild_required_profile() -> None:
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity

    profile = vector_profile_from_identity(
        "chunk.content",
        {
            "model": "legacy/embedding",
            "model_fingerprint": "legacy-fingerprint",
            "dimensions": "not-a-number",
            "dtype": "float32",
            "normalized": False,
        },
        3,
    )

    assert profile["reuse_policy"] == "rebuild_required"
    assert "model" not in profile


async def test_prepare_vector_reuse_skips_rebuild_required_profiles(tmp_path: Path) -> None:
    from sag_api.sag.octx_importer import build_structured_plan
    from sag_api.sag.octx_vector_rebuilder import _vectors_for_role

    package = _transport_only_vector_package(tmp_path)
    plan_path = tmp_path / "transport-only-plan.sqlite3"
    build_structured_plan(package, plan_path, str(uuid.uuid4()))

    class Embedding:
        model = "test/embedding"
        base_url = "https://embedding.invalid/v1"
        dimensions = 3

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        async def batch_generate(self, texts):
            self.calls.append(list(texts))
            return [[0.4, 0.5, 0.6] for _ in texts]

    embedding = Embedding()
    assert prepare_vector_reuse(package, plan_path, embedding) == set()
    generated = await _vectors_for_role(
        "chunk.content",
        [SimpleNamespace(extra_data={"octx": {"record_id": "019c2222-2222-7222-8222-222222222222"}})],
        ["Body"],
        embedding,
        plan_path=plan_path,
    )

    assert generated == [[0.4, 0.5, 0.6]]
    assert embedding.calls == [["Body"]]


def _compatible_reuse_package(
    tmp_path: Path,
    *,
    name: str,
    profiles: list[dict],
    arrow_rows: dict[str, list[tuple[str, list[float]]]],
    dimensions: int = 3,
    chunk_count: int = 1,
) -> Path:
    """Build a sag-structured package whose declared vector profiles are *compatible*.

    Structured data contains `chunk_count` chunks, one event, one entity and one
    event-entity relation; only the first chunk relates to the event. Arrow rows
    are written with input_sha256 values computed from the same records so reuse
    indexing accepts them.
    """
    import pyarrow as pa
    import pyarrow.ipc as ipc

    from sag_api.sag.octx_vector_protocol import ROLE_RECIPES, ROLE_TARGETS, render_recipe_input

    document_id = "019c1234-5678-7abc-8def-0123456789ab"
    chunk_ids = ["019c2222-2222-7222-8222-222222222222", "019c3333-3333-7333-8333-333333333333"][:chunk_count]
    event_id = "019c4444-4444-7444-8444-444444444444"
    entity_id = "019c5555-5555-7555-8555-555555555555"
    source = tmp_path / f"{name}-source"
    source.mkdir()
    (source / "guide.md").write_text(
        f"---\ntype: Reference\ntitle: Guide\noctx:\n  document_id: {document_id}\n---\n# Guide\n",
        encoding="utf-8",
    )
    workspace = tmp_path / f"{name}-workspace"
    create_octx(workspace, source=source, name=name, output=tmp_path / f"{name}-base.octx")
    chunk_records = {
        chunk_id: {
            "id": chunk_id,
            "document_id": document_id,
            "ordinal": index,
            "heading": f"Head{index or ''}",
            "text": f"Body{index or ''}",
        }
        for index, chunk_id in enumerate(chunk_ids)
    }
    _write_jsonl(workspace / "data/chunks.jsonl", list(chunk_records.values()))
    _write_jsonl(
        workspace / "data/events.jsonl",
        [{"id": event_id, "title": "Event", "content": "Event body"}],
    )
    _write_jsonl(workspace / "data/entities.jsonl", [{"id": entity_id, "name": "Entity", "type": "term"}])
    _write_jsonl(workspace / "relations/chunk-events.jsonl", [{"chunk_id": chunk_ids[0], "event_id": event_id}])
    _write_jsonl(
        workspace / "relations/event-entities.jsonl",
        [{"event_id": event_id, "entity_id": entity_id}],
    )

    def record_for(role: str, record_id: str) -> dict:
        if role.startswith("chunk."):
            return chunk_records[record_id]
        if role.startswith("event."):
            return {"id": event_id, "title": "Event", "content": "Event body"}
        if role == "entity.name":
            return {"id": entity_id, "name": "Entity", "type": "term"}
        return {
            "event_id": event_id,
            "entity_id": entity_id,
            "event": {"id": event_id, "title": "Event", "content": "Event body"},
            "entity": {"id": entity_id, "name": "Entity", "type": "term"},
        }

    vectors = workspace / "vectors"
    vectors.mkdir()
    (vectors / "profiles.json").write_text(json.dumps({"profiles": profiles}) + "\n", encoding="utf-8")
    for role, rows in arrow_rows.items():
        target = ROLE_TARGETS[role]
        recipe = ROLE_RECIPES[role]
        hashes = [
            input_sha256(render_recipe_input(recipe, record_for(role, record_id)))
            for record_id, _vector in rows
        ]
        schema = pa.schema(
            [
                pa.field("record_id", pa.string(), nullable=False),
                pa.field("input_sha256", pa.string(), nullable=False),
                pa.field("vector", pa.list_(pa.float32(), dimensions), nullable=False),
            ]
        )
        table = pa.Table.from_arrays(
            [
                pa.array([record_id for record_id, _vector in rows]),
                pa.array(hashes),
                pa.array([vector for _record_id, vector in rows], type=pa.list_(pa.float32(), dimensions)),
            ],
            schema=schema,
        )
        with pa.OSFile(str(vectors / f"{target}.arrow"), "wb") as output:
            with ipc.new_file(output, schema) as writer:
                writer.write_table(table)
    return create_octx(
        workspace,
        version="1.1.0",
        output=tmp_path / f"{name}.octx",
        capabilities={"sag-structured": "0.1", "vectors": "0.1"},
    ).output


def _compatible_identity(dimensions: int) -> dict:
    from sag_api.sag.octx_vector_protocol import embedding_identity

    return embedding_identity(
        SimpleNamespace(
            model="test/embedding",
            base_url="https://embedding.invalid/v1",
            dimensions=dimensions,
        )
    )


@pytest.mark.parametrize("provider", ["lancedb", "es", "pgvector", "oceanbase"])
def test_reset_changes_only_the_vector_destination(tmp_path, provider):
    from aimlab.sag.config import ElasticsearchVectorConfig

    from sag_api.core.config import Settings
    from sag_api.sag.config_builder import build_engine_config
    from sag_api.sag.vector_generation import generation_name

    old = Settings(_env_file=None, data_dir=str(tmp_path), sag_vector_provider=provider)
    generation = uuid.uuid4().hex
    configured = build_engine_config(old.model_copy(update={"active_vector_generation": generation}))
    assert configured.relational == build_engine_config(old).relational
    assert configured.data_dir == str(tmp_path)
    name = generation_name(generation)
    if provider == "lancedb":
        assert Path(configured.vector.path) == tmp_path / "vector-generations" / name
    elif provider == "es":
        assert isinstance(configured.vector, ElasticsearchVectorConfig)
        assert configured.vector.namespace == name
        assert build_engine_config(old).vector.namespace is None
    else:
        assert configured.vector.connection.database == name
        assert configured.vector.connection.database != old.sag_pg_database


async def test_vector_reset_isolated_generation_rebuilds_published_records(tmp_path: Path, monkeypatch) -> None:
    from aimlab.sag import DataEngine
    from aimlab.sag.db.models import SourceChunk
    from aimlab.sag.storage import VectorQuery
    from sqlalchemy import select

    from sag_api.core.config import Settings
    from sag_api.sag.adapters import build_adapters
    from sag_api.sag.config_builder import build_engine_config
    from sag_api.sag.engine_manager import EngineManager
    from sag_api.sag.octx_importer import build_structured_plan, import_structured_plan
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity
    from sag_api.sag.octx_vector_rebuilder import rebuild_vectors

    package = _compatible_reuse_package(
        tmp_path, name="generation-test",
        profiles=[vector_profile_from_identity("chunk.heading", _compatible_identity(3), 3)],
        arrow_rows={"chunk.heading": [("019c2222-2222-7222-8222-222222222222", [0.1, 0.2, 0.3])]},
    )
    namespace = str(uuid.uuid4())
    plan = tmp_path / "structured.sqlite3"
    build_structured_plan(package, plan, namespace)
    source = SimpleNamespace(sag_source_config_id="published-source", config={})
    first = Settings(
        data_dir=str(tmp_path / "knowledge"), embedding_dimensions=9, llm_api_key="fixture",
        embedding_api_key="fixture", _env_file=None,
    )
    generation = uuid.uuid4().hex
    next_settings = first.model_copy(update={"active_vector_generation": generation, "embedding_dimensions": 12})
    manager = EngineManager(first)
    calls = []

    class OfflineEmbedding:
        def __init__(self, dimensions):
            self.dimensions = dimensions

        async def batch_generate(self, texts):
            calls.extend(texts)
            return [[float(index + 1) for index in range(self.dimensions)] for _ in texts]

        async def close(self):
            pass

    adapters = build_adapters()
    adapters.register("embedding", "openai", lambda config: OfflineEmbedding(config.schema_dimensions))
    monkeypatch.setattr("sag_api.sag.vector_reset.build_adapters", lambda: adapters)
    old = DataEngine(build_engine_config(first), health_check=False)
    await old.start()
    target = DataEngine(build_engine_config(next_settings), health_check=False)
    try:
        sessions = old.resources.relational.session_factory()
        await import_structured_plan(
            plan, namespace, source_config_id=source.sag_source_config_id,
            source_name="Published", session_factory=sessions,
        )
        async with sessions() as session:
            document_id = await session.scalar(select(SourceChunk.source_id))
        await rebuild_vectors(
            source.sag_source_config_id, {}, session_factory=sessions, embedding_client=OfflineEmbedding(9),
            vector_store=old.resources.vector,
        )
        assert await manager.count_source_vectors(source, [document_id]) == 6
        assert await manager.count_source_vectors(source, ["unpublished-document"]) == 0
        checkpoints = []

        async def interrupt_after_events(checkpoint):
            checkpoints.append(dict(checkpoint))
            if checkpoint["current_kind"] == "events" and checkpoint["batch_state"] == "completed":
                raise InterruptedError

        with pytest.raises(InterruptedError):
            await manager.rebuild_source_vectors(
                source, [document_id], next_settings, generation, {}, interrupt_after_events,
            )
        calls.clear()
        stats = await manager.rebuild_source_vectors(
            source, [document_id], next_settings, generation, checkpoints[-1], None,
        )
        assert stats == {"chunks": 1, "events": 1, "entities": 1, "event_entities": 1}
        assert len(calls) == 2
        await manager.verify_source_vectors(source, [document_id], next_settings, generation)
        await target.start()
        async def read_hit(engine, dim, collection, field):
            hits = await engine.resources.vector.query(collection, VectorQuery(
                vector=[float(i + 1) for i in range(dim)], vector_field=field, include_vectors=True, limit=1,
            ))
            assert len(hits) == 1
            assert len(hits[0].vectors[field]) == dim
            return hits[0]

        for collection, field in (
            ("source_chunks", "content_vector"), ("event_vectors_wide", "title_vector"),
            ("entity_vectors", "vector"), ("event_entity_vectors", "vector"),
        ):
            original = await read_hit(old, 9, collection, field)
            replacement = await read_hit(target, 12, collection, field)
            assert original.id == replacement.id
            if collection == "event_vectors_wide":
                assert replacement.payload["entity_ids"]
        async with sessions() as session:
            assert await session.scalar(select(SourceChunk.source_id)) == document_id
        missing = await read_hit(target, 12, "entity_vectors", "vector")
        await target.resources.vector.delete("entity_vectors", [missing.id])
        with pytest.raises(RuntimeError, match="Missing or misrouted entities"):
            await manager.verify_source_vectors(source, [document_id], next_settings, generation)
        with pytest.raises(ValueError, match="Cannot remove the default vector generation"):
            await manager.discard_vector_generation(None, [source])
        await old.aclose()
        await manager.apply_settings(next_settings, reset_engines=True)
        assert (Path(first.data_dir) / "lancedb").is_dir()
        await manager.discard_vector_generation(None, [source])
        assert not (Path(first.data_dir) / "lancedb").exists()
        assert (Path(first.data_dir) / "sag.db").is_file()
        from sag_api.sag.vector_generation import generation_name
        from sag_api.upgrades.detector import detect_storage
        from sag_api.upgrades.types import StorageLayout, StorageVersion

        assert (Path(first.data_dir) / "vector-generations" / generation_name(generation)).is_dir()
        probe = detect_storage(StorageLayout.from_settings(next_settings), next_settings)
        assert probe.version is StorageVersion.CURRENT
    finally:
        await target.aclose()
        await old.aclose()


@pytest.mark.parametrize(
    ("configured_dimensions", "generated_vector"),
    [(None, [0.4, 0.5, 0.6]), (2, [0.4, 0.5])],
)
async def test_prepare_vector_reuse_rebuilds_role_when_dimensions_are_unknown_or_mismatched(
    tmp_path: Path,
    configured_dimensions: int | None,
    generated_vector: list[float],
) -> None:
    from sag_api.sag.octx_importer import build_structured_plan
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity

    chunk_id = "019c2222-2222-7222-8222-222222222222"
    profile = vector_profile_from_identity("chunk.content", _compatible_identity(3), 3)
    package = _compatible_reuse_package(
        tmp_path,
        name="dim-mismatch",
        profiles=[profile],
        arrow_rows={"chunk.content": [(chunk_id, [0.1, 0.2, 0.3])]},
    )
    assert validate_octx(package).capabilities["vectors"].valid
    plan_path = tmp_path / "dim-mismatch-plan.sqlite3"
    build_structured_plan(package, plan_path, str(uuid.uuid4()))

    class Embedding:
        model = "test/embedding"
        base_url = "https://embedding.invalid/v1"
        dimensions = configured_dimensions

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        async def batch_generate(self, texts):
            self.calls.append(list(texts))
            return [generated_vector for _ in texts]

    embedding = Embedding()
    # An unknown or mismatched dimension must disable reuse without crashing the import.
    assert prepare_vector_reuse(package, plan_path, embedding) == set()

    from sag_api.sag.octx_vector_rebuilder import _vectors_for_role

    regenerated = await _vectors_for_role(
        "chunk.content",
        [SimpleNamespace(extra_data={"octx": {"record_id": chunk_id}})],
        ["Body"],
        embedding,
        plan_path=plan_path,
    )
    assert regenerated == [generated_vector]
    assert embedding.calls == [["Body"]]


async def test_prepare_vector_reuse_accepts_config_derived_identity(tmp_path: Path) -> None:
    """回归：生产路径传入的引擎资源对象并不携带 embedding 身份。

    ``engine_manager.get_sag_embedding()`` 返回的是 ``LimitedEmbeddingAdapter``，
    它不代理 ``model`` / ``base_url`` / ``dimensions``——仅凭该对象取属性会静默
    拿到默认值，导致 Arrow 向量复用被永久禁用且不报错（每次导入都全量重新嵌入）。
    复用判定因此必须由调用方注入当前配置解析出的身份。
    """
    from sag_api.sag.octx_importer import build_structured_plan
    from sag_api.sag.octx_vector_protocol import (
        configured_embedding_identity,
        vector_profile_from_identity,
    )

    chunk_id = "019c2222-2222-7222-8222-222222222222"
    profile = vector_profile_from_identity("chunk.content", _compatible_identity(3), 3)
    package = _compatible_reuse_package(
        tmp_path,
        name="config-identity",
        profiles=[profile],
        arrow_rows={"chunk.content": [(chunk_id, [0.1, 0.2, 0.3])]},
    )
    plan_path = tmp_path / "config-identity-plan.sqlite3"
    build_structured_plan(package, plan_path, str(uuid.uuid4()))

    class RuntimeAdapter:
        """模拟引擎资源包装对象：只有生成能力，没有身份属性。"""

        async def batch_generate(self, texts):  # pragma: no cover - 复用命中时不应被调用
            raise AssertionError("reuse must not call the embedding provider")

    runtime = RuntimeAdapter()
    assert not hasattr(runtime, "dimensions")

    # 旧路径：只给运行时对象——身份不可得，复用被静默禁用。
    assert prepare_vector_reuse(package, plan_path, runtime) == set()

    # 新路径：注入由当前配置解析的身份——角色可复用。
    identity = configured_embedding_identity(
        SimpleNamespace(
            embedding_model="test/embedding",
            effective_embedding_base_url="https://embedding.invalid/v1",
            embedding_dimensions=3,
        )
    )
    assert identity is not None
    assert prepare_vector_reuse(package, plan_path, runtime, local_identity=identity) == {
        "chunk.content"
    }


async def test_prepare_vector_reuse_works_for_the_default_configuration(tmp_path: Path) -> None:
    """回归：默认配置下，双方 embedding 服务与维度一致时必须能复用向量。

    修复前，默认配置解析不出身份（返回 None），导入侧于是在比较之前就跳过每个
    角色——即使两边配置完全相同，也会全量重新调用 embedding 接口。
    """
    from sag_api.core.config import Settings
    from sag_api.sag.octx_importer import build_structured_plan
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity

    settings = Settings(_env_file=None)
    identity = configured_embedding_identity(settings)
    assert identity is not None, "默认配置必须能解析出 embedding 身份；否则复用永不生效"
    dimensions = int(identity["dimensions"])

    chunk_id = "019c2222-2222-7222-8222-222222222222"
    profile = vector_profile_from_identity("chunk.content", identity, dimensions)
    assert profile.get("reuse_policy", "compatible") == "compatible"

    package = _compatible_reuse_package(
        tmp_path,
        name="default-config",
        profiles=[profile],
        arrow_rows={"chunk.content": [(chunk_id, [0.125] * dimensions)]},
        dimensions=dimensions,
    )
    plan_path = tmp_path / "default-config-plan.sqlite3"
    build_structured_plan(package, plan_path, str(uuid.uuid4()))

    class RuntimeAdapter:
        """引擎资源对象形状：只有生成能力，没有身份属性。"""

        async def batch_generate(self, texts):  # pragma: no cover - 复用命中时不应被调用
            raise AssertionError("reuse must not call the embedding provider")

    assert prepare_vector_reuse(
        package, plan_path, RuntimeAdapter(), local_identity=identity
    ) == {"chunk.content"}


async def test_zero_row_is_rebuilt_while_a_valid_peer_is_reused(tmp_path: Path) -> None:
    from sag_api.sag.octx_importer import build_structured_plan
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity
    from sag_api.sag.octx_vector_rebuilder import _vectors_for_role
    from sag_api.sag.octx_vector_reuse import inspect_vector_reuse_counts

    keys = ["019c2222-2222-7222-8222-222222222222", "019c3333-3333-7333-8333-333333333333"]
    identity = _compatible_identity(3)
    role = "chunk.content"
    package = _compatible_reuse_package(
        tmp_path, name="zero-row", profiles=[vector_profile_from_identity(role, identity, 3)],
        arrow_rows={role: [(keys[0], [1.0, 0.0, 0.0]), (keys[1], [0.0, 0.0, 0.0])]}, chunk_count=2,
    )
    assert inspect_vector_reuse_counts(package, local_identity=identity) == {role: 1}
    plan = tmp_path / "plan.sqlite3"
    build_structured_plan(package, plan, str(uuid.uuid4()))

    class Embedding:
        dimensions = 3

        async def batch_generate(self, texts):
            assert texts == ["Body1"]
            return [[0.0, 1.0, 0.0]]

    model = Embedding()
    assert prepare_vector_reuse(package, plan, model, local_identity=identity) == {role}
    records = [SimpleNamespace(extra_data={"octx": {"record_id": key}}) for key in keys]
    result = await _vectors_for_role(role, records, ["Body", "Body1"], model, plan_path=plan)
    assert result == [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]


async def test_partial_coverage_role_reuses_available_rows_and_rebuilds_missing(tmp_path: Path) -> None:
    from octx import vector_profile_fingerprint

    from sag_api.sag.octx_importer import build_structured_plan
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity

    chunk_id = "019c2222-2222-7222-8222-222222222222"
    chunk2_id = "019c3333-3333-7333-8333-333333333333"
    heading_profile = vector_profile_from_identity("chunk.heading", _compatible_identity(3), 3)
    content_profile = vector_profile_from_identity("chunk.content", _compatible_identity(3), 3)
    content_profile["coverage"] = "partial"
    content_profile["fingerprint"] = vector_profile_fingerprint(content_profile)
    package = _compatible_reuse_package(
        tmp_path,
        name="partial-coverage",
        profiles=[heading_profile, content_profile],
        arrow_rows={
            "chunk.heading": [(chunk_id, [0.1, 0.2, 0.3]), (chunk2_id, [0.2, 0.3, 0.4])],
            "chunk.content": [(chunk_id, [0.1, 0.2, 0.3])],
        },
        chunk_count=2,
    )
    assert validate_octx(package).capabilities["vectors"].valid
    plan_path = tmp_path / "partial-coverage-plan.sqlite3"
    build_structured_plan(package, plan_path, str(uuid.uuid4()))

    class Embedding:
        model = "test/embedding"
        base_url = "https://embedding.invalid/v1"
        dimensions = 3

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        async def batch_generate(self, texts):
            self.calls.append(list(texts))
            return [[0.4, 0.5, 0.6] for _ in texts]

    embedding = Embedding()
    # Compatible partial coverage should index the available rows so only the
    # missing records are regenerated.
    assert prepare_vector_reuse(package, plan_path, embedding) == {"chunk.heading", "chunk.content"}

    from sag_api.sag.octx_vector_rebuilder import _vectors_for_role

    records = [
        SimpleNamespace(extra_data={"octx": {"record_id": chunk_id}}),
        SimpleNamespace(extra_data={"octx": {"record_id": chunk2_id}}),
    ]
    reused_heading = await _vectors_for_role(
        "chunk.heading",
        records,
        ["Head", "Head1"],
        embedding,
        plan_path=plan_path,
    )
    assert reused_heading == [pytest.approx([0.1, 0.2, 0.3]), pytest.approx([0.2, 0.3, 0.4])]
    assert embedding.calls == []

    regenerated_content = await _vectors_for_role(
        "chunk.content",
        records,
        ["Body", "Body1"],
        embedding,
        plan_path=plan_path,
    )
    assert regenerated_content == [pytest.approx([0.1, 0.2, 0.3]), pytest.approx([0.4, 0.5, 0.6])]
    assert embedding.calls == [["Body1"]]
    # The runtime payload must still match the hash recorded during preflight.
    changed = await _vectors_for_role(
        "chunk.heading", records, ["Custom", "Head1"], embedding, plan_path=plan_path,
    )
    assert changed == [[0.4, 0.5, 0.6], pytest.approx([0.2, 0.3, 0.4])]
    assert embedding.calls[-1] == ["Custom"]


async def test_import_reuses_declared_roles_and_rebuilds_undeclared_roles(tmp_path: Path) -> None:
    from sag_api.sag.octx_importer import build_structured_plan, import_structured_plan
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity
    from sag_api.sag.octx_vector_rebuilder import rebuild_vectors

    chunk_id = "019c2222-2222-7222-8222-222222222222"
    identity = _compatible_identity(3)
    profiles = [
        vector_profile_from_identity("chunk.heading", identity, 3),
        vector_profile_from_identity("chunk.content", identity, 3),
    ]
    package = _compatible_reuse_package(
        tmp_path,
        name="partial-roles",
        profiles=profiles,
        arrow_rows={
            "chunk.heading": [(chunk_id, [0.1, 0.2, 0.3])],
            "chunk.content": [(chunk_id, [0.1, 0.2, 0.3])],
        },
    )
    assert validate_octx(package).capabilities["vectors"].valid

    class TrackingEmbedding:
        model = "test/embedding"
        base_url = "https://embedding.invalid/v1"
        dimensions = 3

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        async def batch_generate(self, texts):
            self.calls.append(list(texts))
            return [[0.4, 0.5, 0.6] for _ in texts]

    embedding = TrackingEmbedding()
    plan_path = tmp_path / "partial-roles-plan.sqlite3"
    namespace = str(uuid.uuid4())
    build_structured_plan(package, plan_path, namespace)
    assert prepare_vector_reuse(package, plan_path, embedding) == {"chunk.heading", "chunk.content"}

    from aimlab.sag.db.schema import create_missing_relation_tables
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    class VectorStore:
        def __init__(self) -> None:
            self.collections: list[str] = []
            self.records: dict[str, list[Any]] = {}

        async def upsert(self, collection, records):
            from aimlab.sag.storage import BulkResult

            assert all(record.payload["data_source_id"] == "shadow-partial-roles" for record in records)
            self.collections.append(collection)
            self.records.setdefault(collection, []).extend(records)
            return BulkResult(succeeded_ids=tuple(record.id for record in records))

        async def publish(self, collections):
            self.published = tuple(collections)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'partial-roles-sag.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await create_missing_relation_tables(engine, "normal")
    await import_structured_plan(
        plan_path,
        namespace,
        source_config_id="shadow-partial-roles",
        source_name="Shadow",
        session_factory=sessions,
    )
    store = VectorStore()
    try:
        stats = await rebuild_vectors(
            "shadow-partial-roles",
            {},
            session_factory=sessions,
            embedding_client=embedding,
            vector_store=store,
            package_path=package,
            plan_path=plan_path,
        )
    finally:
        await engine.dispose()

    assert stats == {"chunks": 1, "events": 1, "entities": 1, "event_entities": 1}
    assert store.collections == [
        "source_chunks",
        "event_vectors_wide",
        "entity_vectors",
        "event_entity_vectors",
    ]
    # Declared chunk roles are reused: no embedding call and stored vectors
    # match the package payload.
    chunk_vectors = store.records["source_chunks"][0].vectors
    assert chunk_vectors["heading_vector"] == pytest.approx([0.1, 0.2, 0.3])
    assert chunk_vectors["content_vector"] == pytest.approx([0.1, 0.2, 0.3])
    # Undeclared roles are rebuilt through the embedding provider.
    relation = store.records["event_entity_vectors"][0].payload
    assert embedding.calls == [
        ["Event"],
        ["Event\n\nEvent body"],
        ["Entity"],
        [f"{relation['event_id']}-{relation['entity_id']}"],
    ]


def test_export_profile_is_rebuild_required_when_stored_dimensions_disagree() -> None:
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity

    # The stored identity claims 3 dimensions but the role really holds 2:
    # the identity is no longer provable, so the profile must degrade to
    # rebuild_required instead of claiming compatibility.
    profile = vector_profile_from_identity("chunk.content", _compatible_identity(3), 2)

    assert profile["reuse_policy"] == "rebuild_required"
    assert "model" not in profile
    assert "fingerprint" not in profile


async def test_rebuild_vectors_falls_back_to_generation_when_reuse_preparation_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aimlab.sag.db.models import DataSource, SourceChunk

    from sag_api.sag import octx_vector_reuse
    from sag_api.sag.octx_vector_rebuilder import rebuild_vectors

    def broken_prepare(*_args, **_kwargs):
        raise OSError("temporary vector payload disappeared")

    monkeypatch.setattr(octx_vector_reuse, "prepare_vector_reuse", broken_prepare)

    class TrackingEmbedding:
        model = "test/embedding"
        base_url = "https://embedding.invalid/v1"
        dimensions = 3

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        async def batch_generate(self, texts):
            self.calls.append(list(texts))
            return [[0.4, 0.5, 0.6] for _ in texts]

    class VectorStore:
        def __init__(self) -> None:
            self.collections: list[str] = []

        async def upsert(self, collection, records):
            from aimlab.sag.storage import BulkResult

            self.collections.append(collection)
            return BulkResult(succeeded_ids=tuple(record.id for record in records))

        async def publish(self, collections):
            self.published = tuple(collections)

    from aimlab.sag.db.schema import create_missing_relation_tables
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fallback-sag.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await create_missing_relation_tables(engine, "normal")
    async with sessions() as session:
        session.add(DataSource(id="src-fallback", name="Fallback"))
        session.add(
            SourceChunk(
                id="019c2222-2222-7222-8222-222222222222",
                data_source_id="src-fallback",
                source_type="article",
                source_id="article-fallback",
                heading="Head",
                content="Body",
                rank=0,
                chunk_length=8,
            )
        )
        await session.commit()

    embedding = TrackingEmbedding()
    store = VectorStore()
    checkpoint: dict = {}
    try:
        stats = await rebuild_vectors(
            "src-fallback",
            checkpoint,
            session_factory=sessions,
            embedding_client=embedding,
            vector_store=store,
            package_path=tmp_path / "unused.octx",
            plan_path=tmp_path / "unused-plan.sqlite3",
        )
    finally:
        await engine.dispose()

    assert stats == {"chunks": 1, "events": 0, "entities": 0, "event_entities": 0}
    assert store.collections == ["source_chunks"]
    assert checkpoint["reusable_roles"] == []
    # The failure degraded to a full generation path instead of crashing.
    assert embedding.calls == [["Body"], ["Head"]]


def test_vector_arrow_conversion_reuses_float_lists_without_flattening_them() -> None:
    import pyarrow as pa

    from sag_api.sag.octx_vector_protocol import (
        _float_vector,
        _normalize_arrow_vector_column,
        _vector_array,
    )

    stored = [0.1, 0.2, 0.3]

    assert _float_vector(stored) is stored
    array = _vector_array([stored, [0.4, 0.5, 0.6]], dimension=3)
    assert array.to_pylist() == [
        pytest.approx([0.1, 0.2, 0.3]),
        pytest.approx([0.4, 0.5, 0.6]),
    ]
    variable = pa.array([[0.1, 0.2], [0.3, 0.4]], type=pa.list_(pa.float32()))
    normalized = _normalize_arrow_vector_column(variable)
    assert pa.types.is_fixed_size_list(normalized.type)
    assert normalized.type.list_size == 2
    assert normalized.to_pylist() == variable.to_pylist()


def test_arrow_reuse_selects_sparse_rows_from_multiple_batches(tmp_path: Path) -> None:
    import sqlite3

    import pyarrow as pa
    import pyarrow.ipc as ipc

    plan = tmp_path / "plan.sqlite3"
    payload = tmp_path / "vectors.arrow"
    schema = pa.schema([("vector", pa.list_(pa.float32(), 2))])
    with ipc.new_file(str(payload), schema) as writer:
        for first in (0, 3):
            vectors = [[i, -i] for i in range(first, first + 3)]
            writer.write_batch(pa.record_batch([pa.array(vectors, type=schema.field(0).type)], schema=schema))

    with ArrowVectorReuseReader(plan) as reader:
        with sqlite3.connect(plan) as db:
            db.execute("INSERT INTO vector_reuse_sources VALUES ('role', 'test', ?, 2)", (str(payload),))
            db.executemany(
                "INSERT INTO vector_reuse_locations VALUES ('role', ?, ?, ?, 'hash')",
                [(str(i), i // 3, i % 3) for i in range(6)],
            )
        selected = reader.get_many("role", ["5", "missing", "1", "3"])
    assert selected == {"1": [1.0, -1.0], "3": [3.0, -3.0], "5": [5.0, -5.0]}


def test_reused_vector_batch_size_stays_inside_memory_budget() -> None:
    from sag_api.sag.octx_vector_rebuilder import _effective_reuse_batch_size

    assert _effective_reuse_batch_size(500, dimensions=1024, role_count=1) == 500
    assert _effective_reuse_batch_size(2000, dimensions=4096, role_count=2) == 512
    assert _effective_reuse_batch_size(40, dimensions=1024, role_count=1) == 40


def test_octx_reuse_optimization_has_safe_defaults() -> None:
    from sag_api.core.config import Settings

    configured = Settings(_env_file=None)

    assert configured.octx_arrow_vector_reuse_enabled is True
    assert configured.octx_reused_vector_batch_size == 500
    assert configured.octx_vector_progress_interval_seconds == 1.0


async def test_public_get_many_fallback_checks_the_returned_partition():
    from aimlab.sag.core.adapters import VectorRecord

    from sag_api.sag.octx_vector_protocol import _iter_vector_batches

    class PublicAdapter:
        async def get_many(self, collection, ids):
            assert collection == "source_chunks"
            return [
                VectorRecord(key, {"data_source_id": key}, {"content_vector": [1.0, 2.0]})
                for key in ids
            ]

    result = [
        item async for rows, _ in _iter_vector_batches(
            PublicAdapter(), "source_chunks", "content_vector", role="chunk.content",
            routing="mine", batch_size=1,
            records_by_local_id={key: (key, {"text": key}) for key in ("mine", "other")},
        ) for item, _ in rows
    ]
    assert result == ["mine"]


@pytest.mark.parametrize("missing", [False, True])
async def test_lancedb_arrow_stream_exports_large_role_without_python_vector_materialization(
    tmp_path: Path, missing: bool,
) -> None:
    import pyarrow as pa
    import pyarrow.ipc as ipc
    from aimlab.sag.core.adapters import Capability
    from aimlab.sag.core.adapters.limited import LimitedVectorStore

    row_count = 5001
    workspace = tmp_path / "workspace"
    records = [
        {
            "id": f"chunk-{index:05d}",
            "document_id": "doc-1",
            "ordinal": index,
            "heading": f"Heading {index}",
            "text": f"Body {index}",
        }
        for index in range(row_count)
    ]
    _write_jsonl(workspace / "data/chunks.jsonl", records)
    _write_jsonl(workspace / "data/events.jsonl", [])
    _write_jsonl(workspace / "data/entities.jsonl", [])
    _write_jsonl(workspace / "relations/event-entities.jsonl", [])

    vectors = {f"local-{index:05d}": [float(index), float(index + 1)] for index in range(row_count)}
    streamed_ids = [*vectors, "local-00000", "local-extra"]
    vectors["local-extra"] = None  # An unselected row must not invalidate this role.
    if missing:
        vectors["local-00501"] = None
        streamed_ids.remove("local-00502")
        vectors["local-00504"] = [None, 1.0]
        vectors["local-00505"] = [float("nan"), 1.0]
    scans = []

    class RenamedStore:
        provider = "custom"
        capabilities = frozenset({Capability.VECTOR_SCAN})

        async def read_vector_batches(self, collection, fields, *, data_source_id, batch_size, **kwargs):
            scans.append((collection, fields, data_source_id, batch_size, kwargs))
            ids = sorted(streamed_ids)
            batch = pa.record_batch({
                "id": ids,
                "data_source_id": [data_source_id] * len(ids),
                "heading_vector": pa.array([vectors[key] for key in ids], type=pa.list_(pa.float32(), 2)),
            })
            for offset in range(0, len(ids), batch_size):
                yield batch.slice(offset, batch_size)

    class Embedding:
        model = "test/embedding"
        base_url = "https://embedding.invalid/v1"
        dimensions = 2

    from sag_api.sag.octx_vector_manifest import VectorExportManifest

    manifest_path = tmp_path / "vector-export.sqlite3"
    with VectorExportManifest(manifest_path) as manifest:
        for index, record in enumerate(records):
            manifest.add(
                "chunk.heading",
                f"local-{index:05d}",
                record["id"],
                input_sha256(render_role_input("chunk.heading", record)),
            )

    roles = await write_existing_vector_payload(
        workspace,
        LimitedVectorStore(RenamedStore(), SimpleNamespace()),
        Embedding(),
        manifest_path=manifest_path,
        routing="source-config-1",
        batch_size=500,
    )

    assert roles == {"chunk.heading"}
    assert scans == [(
        "source_chunks", ["heading_vector"], "source-config-1", 500,
        {"ids": None, "required_fields": ()},
    )]
    with pa.memory_map(str(workspace / "vectors/chunk_heading.arrow"), "r") as source:
        table = ipc.open_file(source).read_all()
    profile, = json.loads((workspace / "vectors/profiles.json").read_text())["profiles"]
    assert profile["coverage"] == ("partial" if missing else "complete")
    assert table.num_rows == row_count - (4 if missing else 0)
    if missing:
        assert table.column("record_id")[501].as_py() == "chunk-00503"
        assert table.column("vector")[501].as_py() == pytest.approx([503.0, 504.0])
        assert table.column("input_sha256")[501].as_py() == input_sha256("Heading 503")
        assert table.column("record_id")[502].as_py() == "chunk-00506"
        assert table.column("vector")[502].as_py() == pytest.approx([506.0, 507.0])
    assert table.column("record_id").to_pylist()[:2] == ["chunk-00000", "chunk-00001"]
    assert table.column("vector")[0].as_py() == pytest.approx([0.0, 1.0])
    assert table.column("vector")[-1].as_py() == pytest.approx([5000.0, 5001.0])


@pytest.mark.parametrize("versioned", [True, False])
async def test_vector_export_skips_empty_rows_in_public_adapter(tmp_path: Path, versioned: bool) -> None:
    import pyarrow.ipc as ipc

    keys = ["absent", "null", "empty", "invalid", "zero", "nonfinite", "tiny", "wide", "valid"]
    _write_jsonl(tmp_path / "data/chunks.jsonl", [{"id": key, "text": key} for key in keys])
    for path in ("data/events", "data/entities", "relations/event-entities"):
        _write_jsonl(tmp_path / f"{path}.jsonl", [])

    class Store:
        async def fetch_vector_fields(self, _index, _ids, fields):
            rows = {
                "null": None, "empty": [], "invalid": [None, 1.0],
                "zero": [0.0, 0.0], "nonfinite": [float("inf"), 0.5], "tiny": [1e-40, 0.0], "wide": [1.0] * 3,
                "valid": [0.25, 0.5] if fields == ["content_vector"] else None,
            }
            return {key: {fields[0]: value} for key, value in rows.items()}

    identity = _compatible_identity(2)
    if not versioned:
        identity.pop("input_formatter")
    roles = await write_existing_vector_payload(
        tmp_path, Store(), None, vector_identity=identity,
        source_ids={role: {key: key for key in keys} for role in ("chunk.heading", "chunk.content")},
        batch_size=2,
    )
    assert roles == {"chunk.content"}
    profile, = json.loads((tmp_path / "vectors/profiles.json").read_text(encoding="utf-8"))["profiles"]
    assert (profile.get("reuse_policy") == "rebuild_required") is not versioned
    assert not (tmp_path / "vectors/chunk_heading.arrow").exists()
    with ipc.open_file(str(tmp_path / "vectors/chunk_content.arrow")) as reader:
        assert reader.read_all().to_pylist() == [
            {"record_id": "valid", "input_sha256": input_sha256("valid"), "vector": [0.25, 0.5]}
        ]


async def test_write_vector_payload_creates_valid_vectors_v01_package(tmp_path: Path) -> None:
    vector_a = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]
    vector_b = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1]
    doc_id = "019c1234-5678-7abc-8def-0123456789ab"
    chunk_id = "019c2222-2222-7222-8222-222222222222"
    event_id = "019c4444-4444-7444-8444-444444444444"
    entity_id = "019c5555-5555-7555-8555-555555555555"
    source = tmp_path / "source"
    source.mkdir()
    (source / "guide.md").write_text(
        f"---\ntype: Reference\ntitle: Guide\noctx:\n  document_id: {doc_id}\n---\n# Guide\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    create_octx(workspace, source=source, name="SAG vectors", output=tmp_path / "base.octx")
    _write_jsonl(
        workspace / "data/chunks.jsonl",
        [{"id": chunk_id, "document_id": doc_id, "ordinal": 0, "heading": "Head", "text": "Body"}],
    )
    _write_jsonl(
        workspace / "data/events.jsonl",
        [{"id": event_id, "title": "Event", "content": "Event body"}],
    )
    _write_jsonl(workspace / "data/entities.jsonl", [{"id": entity_id, "name": "Entity", "type": "term"}])
    _write_jsonl(workspace / "relations/chunk-events.jsonl", [{"chunk_id": chunk_id, "event_id": event_id}])
    _write_jsonl(
        workspace / "relations/event-entities.jsonl",
        [{"event_id": event_id, "entity_id": entity_id, "description": "mentions"}],
    )

    class Embedding:
        model = "test/embedding"
        base_url = "https://embedding.invalid/v1"
        dimensions = 9
        calls: list[list[str]] = []

        async def batch_generate(self, texts):
            self.calls.append(list(texts))
            return [vector_a for _ in texts]

    relation_key = f"event_entity:{event_id}:{entity_id}"
    source_ids = {
        "chunk.heading": {chunk_id: chunk_id},
        "chunk.content": {chunk_id: chunk_id},
        "event.title": {event_id: event_id},
        "event.content": {event_id: event_id},
        "entity.name": {entity_id: entity_id},
        "event_entity.relation": {relation_key: relation_key},
    }

    class ExistingVectors:
        async def fetch_vector_fields(self, index, ids, fields):
            return {record_id: {field: vector_a for field in fields} for record_id in ids}

    roles = await write_existing_vector_payload(
        workspace,
        ExistingVectors(),
        Embedding(),
        source_ids=source_ids,
        batch_size=2,
    )
    package = create_octx(
        workspace,
        version="1.1.0",
        output=tmp_path / "vectors.octx",
        capabilities={"sag-structured": "0.1", "vectors": "0.1"},
    ).output

    assert roles == {
        "chunk.heading",
        "chunk.content",
        "event.title",
        "event.content",
        "entity.name",
        "event_entity.relation",
    }
    report = validate_octx(package)
    assert report.capabilities["vectors"].valid
    with open_octx(package) as opened:
        relation = opened.read_vector_table("event_entity_relation").to_pylist()[0]
        assert opened.read_vector_table("chunk_content").to_pylist()[0]["input_sha256"] == input_sha256("Body")
    assert relation["record_id"] == f"event_entity:{event_id}:{entity_id}"

    from sag_api.sag.octx_importer import build_structured_plan

    plan_path = tmp_path / "plan.sqlite3"
    namespace = str(uuid.uuid4())
    build_structured_plan(package, plan_path, namespace)
    assert (
        prepare_vector_reuse(
            package,
            plan_path,
            Embedding(),
            prevalidated_vector_valid=False,
        )
        == set()
    )
    reusable = prepare_vector_reuse(package, plan_path, Embedding())

    assert reusable == roles
    import sqlite3

    with sqlite3.connect(plan_path) as connection:
        reuse_columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(vector_reuse_locations)")
        }
        assert reuse_columns == {
            "role",
            "record_id",
            "batch_index",
            "row_index",
            "input_sha256",
        }
        assert connection.execute(
            "SELECT COUNT(*) FROM vector_reuse_locations"
        ).fetchone() == (6,)
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vector_reuse'"
        ).fetchone() is None

    with ArrowVectorReuseReader(plan_path) as reuse_reader:
        assert reuse_reader.get_many("chunk.content", [chunk_id]) == {
            chunk_id: pytest.approx(vector_a)
        }
    assert get_reused_vector(plan_path, "chunk.content", chunk_id) == pytest.approx(vector_a)

    from sag_api.sag.octx_vector_rebuilder import _vectors_for_role

    class NoEmbedding:
        async def batch_generate(self, _texts):
            raise AssertionError("compatible OCTX vector must skip Embedding")

    reused = await _vectors_for_role(
        "chunk.content",
        [SimpleNamespace(extra_data={"octx": {"record_id": chunk_id}})],
        ["Body"],
        NoEmbedding(),
        reuse_reader=ArrowVectorReuseReader(plan_path),
    )
    assert len(reused) == 1
    assert reused[0] == pytest.approx(vector_a)

    class BatchReader:
        calls: list[tuple[str, list[str]]] = []

        def get_many(self, role: str, record_ids: list[str], *, texts):
            assert texts == ["A", "B"]
            self.calls.append((role, list(record_ids)))
            return {
                "chunk-a": vector_a,
                "chunk-b": vector_b,
            }

    batch_reader = BatchReader()
    batch_reused = await _vectors_for_role(
        "chunk.content",
        [
            SimpleNamespace(extra_data={"octx": {"record_id": "chunk-a"}}),
            SimpleNamespace(extra_data={"octx": {"record_id": "chunk-b"}}),
        ],
        ["A", "B"],
        NoEmbedding(),
        reuse_reader=batch_reader,
    )

    assert batch_reader.calls == [("chunk.content", ["chunk-a", "chunk-b"])]
    assert batch_reused == [
        pytest.approx(vector_a),
        pytest.approx(vector_b),
    ]

    class BrokenReader:
        def get_many(self, _role: str, _record_ids: list[str], *, texts):
            raise OSError("temporary Arrow payload disappeared")

    class FallbackEmbedding:
        calls: list[list[str]] = []

        async def batch_generate(self, texts):
            self.calls.append(list(texts))
            return [vector_b for _ in texts]

    fallback_embedding = FallbackEmbedding()
    fallback = await _vectors_for_role(
        "chunk.content",
        [SimpleNamespace(extra_data={"octx": {"record_id": "chunk-a"}})],
        ["A"],
        fallback_embedding,
        reuse_reader=BrokenReader(),
    )

    assert fallback == [vector_b]
    assert fallback_embedding.calls == [["A"]]

    from aimlab.sag import DataEngine
    from aimlab.sag.storage import Filter, VectorQuery

    from sag_api.core.config import Settings
    from sag_api.sag.config_builder import build_engine_config
    from sag_api.sag.octx_importer import import_structured_plan
    from sag_api.sag.octx_vector_rebuilder import rebuild_vectors

    target_dir = tmp_path / "target-engine"
    settings = Settings(
        data_dir=str(target_dir),
        llm_api_key="fixture",
        embedding_api_key="fixture",
        embedding_dimensions=9,
        _env_file=None,
    )
    data_engine = DataEngine(build_engine_config(settings), health_check=False)
    await data_engine.start()
    sessions = data_engine.resources.relational.session_factory()

    class CompatibleNoEmbedding:
        model = "test/embedding"
        base_url = "https://embedding.invalid/v1"
        dimensions = 9

        async def batch_generate(self, _texts):
            raise AssertionError("full compatible package must skip all Embedding calls")

    try:
        await import_structured_plan(
            plan_path,
            namespace,
            source_config_id="shadow-vectors-v02",
            source_name="Shadow",
            session_factory=sessions,
        )
        stats = await rebuild_vectors(
            "shadow-vectors-v02",
            {},
            session_factory=sessions,
            embedding_client=CompatibleNoEmbedding(),
            vector_store=data_engine.resources.vector,
            package_path=package,
            plan_path=plan_path,
        )
        names = await data_engine.resources.vector.schema_object_names()
        hits = await data_engine.resources.vector.query(
            "source_chunks",
            VectorQuery(
                vector=vector_a,
                vector_field="content_vector",
                filters=Filter.eq("data_source_id", "shadow-vectors-v02"),
                limit=1,
            ),
        )
    finally:
        await data_engine.aclose()

    assert stats == {"chunks": 1, "events": 1, "entities": 1, "event_entities": 1}
    assert names >= {
        "source_chunks",
        "event_vectors_wide",
        "entity_vectors",
        "event_entity_vectors",
    }
    assert hits and hits[0].payload["data_source_id"] == "shadow-vectors-v02"

    existing_workspace = tmp_path / "existing-workspace"
    shutil.copytree(workspace, existing_workspace)
    shutil.rmtree(existing_workspace / "vectors")
    source_ids = {
        "chunk.heading": {chunk_id: "local-chunk"},
        "chunk.content": {chunk_id: "local-chunk"},
        "event.title": {event_id: "local-event"},
        "event.content": {event_id: "local-event"},
        "entity.name": {entity_id: "local-entity"},
        "event_entity.relation": {relation_key: "local-relation"},
    }

    existing_roles = await write_existing_vector_payload(
        existing_workspace,
        ExistingVectors(),
        Embedding(),
        source_ids=source_ids,
    )
    existing_package = create_octx(
        existing_workspace,
        version="1.2.0",
        output=tmp_path / "existing-vectors.octx",
        capabilities={"sag-structured": "0.1", "vectors": "0.1"},
    ).output

    assert existing_roles == roles
    assert validate_octx(existing_package).capabilities["vectors"].valid

    unavailable_workspace = tmp_path / "unavailable-workspace"
    shutil.copytree(workspace, unavailable_workspace)
    shutil.rmtree(unavailable_workspace / "vectors")

    from aimlab.sag.core.adapters.limited import LimitedVectorStore

    class UnavailableAdapter:
        provider = "lancedb"
        capabilities = frozenset()

        def read_vector_batches(self, *args, **kwargs):
            raise ConnectionError("vector store unavailable")

    unavailable_roles = await write_existing_vector_payload(
        unavailable_workspace,
        LimitedVectorStore(UnavailableAdapter(), SimpleNamespace()),
        Embedding(),
        source_ids=source_ids,
    )

    assert unavailable_roles == set()
    assert not (unavailable_workspace / "vectors").exists()

    mismatched_plan = tmp_path / "mismatched-plan.sqlite3"
    build_structured_plan(package, mismatched_plan, namespace)

    class DifferentEmbedding(Embedding):
        model = "different/embedding-v2"
        dimensions = 3
        calls: list[list[str]] = []

        async def batch_generate(self, texts):
            self.calls.append(list(texts))
            return [[0.4, 0.5, 0.6] for _ in texts]

    different = DifferentEmbedding()
    assert prepare_vector_reuse(package, mismatched_plan, different) == set()
    regenerated = await _vectors_for_role(
        "chunk.content",
        [SimpleNamespace(extra_data={"octx": {"record_id": chunk_id}})],
        ["Body"],
        different,
        plan_path=mismatched_plan,
    )
    assert regenerated == [[0.4, 0.5, 0.6]]
    assert different.calls == [["Body"]]

    tampered_workspace = tmp_path / "tampered-workspace"
    shutil.copytree(workspace, tampered_workspace)
    heading_path = tampered_workspace / "vectors/chunk_heading.arrow"
    import pyarrow as pa
    import pyarrow.ipc as ipc

    with pa.memory_map(str(heading_path), "r") as source_file:
        heading_table = ipc.open_file(source_file).read_all()
    heading_table = heading_table.set_column(
        heading_table.schema.get_field_index("input_sha256"),
        heading_table.schema.field("input_sha256"),
        pa.array(["0" * 64] * heading_table.num_rows, type=pa.string()),
    )
    replacement_path = heading_path.with_suffix(".arrow.tmp")
    with pa.OSFile(str(replacement_path), "wb") as output_file:
        with ipc.new_file(output_file, heading_table.schema) as writer:
            writer.write_table(heading_table)
    replacement_path.replace(heading_path)
    tampered_package = create_octx(
        tampered_workspace,
        version="1.3.0",
        output=tmp_path / "tampered-input-hash.octx",
        capabilities={"sag-structured": "0.1", "vectors": "0.1"},
    ).output
    tampered_plan = tmp_path / "tampered-plan.sqlite3"
    build_structured_plan(tampered_package, tampered_plan, namespace)

    hash_checked_roles = prepare_vector_reuse(tampered_package, tampered_plan, Embedding())

    assert "chunk.heading" not in hash_checked_roles
    assert hash_checked_roles == roles - {"chunk.heading"}
