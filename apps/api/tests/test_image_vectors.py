"""独立图片向量表（document_images）：过滤规则、模型开关、入库/检索/删除同步测试。"""

from __future__ import annotations

import struct
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from sag_api.core.config import Settings
from sag_api.sag import RetrievedSection, SearchOutcome
from sag_api.sag.image_vectors import (
    delete_by_document,
    delete_by_source,
    extract_document_images,
    index_document_images,
    index_document_images_if_enabled,
    is_image_embedding_enabled,
    search_images,
    should_index_image,
)
from sag_api.schemas.search import GlobalSearchRequest, SearchRequest


def _make_png(width: int, height: int) -> bytes:
    """生成最小合法 PNG 字节，仅用于测试尺寸解析与过滤逻辑。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class _FakeMultimodalAdapter:
    def __init__(self, vectors_by_hint: dict[str, list[float]]) -> None:
        self.config = SimpleNamespace(schema_dimensions=len(next(iter(vectors_by_hint.values()), [0] * 4)))
        self.vectors_by_hint = vectors_by_hint
        self.calls: list[list[dict[str, str]]] = []

    async def batch_generate_multimodal(self, items: list[dict[str, str]]) -> list[list[float]]:
        self.calls.append(items)
        results: list[list[float]] = []
        for item in items:
            text = item.get("text", "")
            matched = None
            for key, vec in self.vectors_by_hint.items():
                if key in text:
                    matched = vec
                    break
            results.append(matched or [0.0, 0.0, 0.0, 1.0])
        return results

    async def close(self) -> None:
        return None


def test_model_compatibility_switch():
    vl_settings = Settings(
        _env_file=None,
        embedding_model="qwen3-vl-embedding",
        embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        embedding_api_key="sk-test",
    )
    text_settings = Settings(
        _env_file=None,
        embedding_model="Qwen/Qwen3-Embedding-4B",
        embedding_base_url="https://api.302ai.cn/v1",
        embedding_api_key="sk-test",
    )

    assert is_image_embedding_enabled(vl_settings) is True
    assert is_image_embedding_enabled(text_settings) is False


def test_multimodal_embedding_uses_configured_input_token_limit():
    from sag_api.sag.image_vectors import build_multimodal_embedding_adapter

    configured = Settings(
        _env_file=None,
        embedding_model="qwen3-vl-embedding",
        embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        embedding_api_key="sk-test",
        embedding_max_tokens=4096,
    )

    adapter = build_multimodal_embedding_adapter(configured)

    assert adapter.config.max_tokens == 4096


@pytest.mark.asyncio
async def test_text_only_model_skips_image_indexing_silently(tmp_path: Path):
    text_settings = Settings(
        _env_file=None,
        data_dir=str(tmp_path / "engine"),
        upload_dir=str(tmp_path / "uploads"),
        embedding_model="Qwen/Qwen3-Embedding-4B",
    )
    count = await index_document_images_if_enabled(
        settings=text_settings,
        source_id="src-1",
        document_id="doc-1",
        markdown="![](a.assets/images/page_1_image_0.png)",
    )
    assert count == 0


def test_should_index_image_filters_equations_icons_and_non_raster(tmp_path: Path):
    good = tmp_path / "page_2_image_8.png"
    good.write_bytes(_make_png(400, 300))

    eq = tmp_path / "page_10_equation_8.png"
    eq.write_bytes(_make_png(400, 300))

    tiny = tmp_path / "page_1_icon.png"
    tiny.write_bytes(_make_png(48, 48))

    strip = tmp_path / "page_1_divider.png"
    strip.write_bytes(_make_png(900, 90))

    svg = tmp_path / "diagram.svg"
    svg.write_text("<svg></svg>", encoding="utf-8")

    assert should_index_image(str(good), good.name) is True
    assert should_index_image(str(eq), eq.name) is False
    assert should_index_image(str(tiny), tiny.name) is False
    assert should_index_image(str(strip), strip.name) is False
    assert should_index_image(str(svg), svg.name) is False


def test_extract_document_images_collects_heading_and_caption_and_skips_equations(tmp_path: Path):
    upload_dir = tmp_path / "uploads"
    assets_dir = "doc.pdf.parsed.mineru-v1.assets"
    img_dir = upload_dir / "src-1" / assets_dir / "images"
    img_dir.mkdir(parents=True)
    (img_dir / "page_2_image_8.png").write_bytes(_make_png(320, 240))
    (img_dir / "page_4_equation_0.png").write_bytes(_make_png(320, 240))

    markdown = (
        "## 1. 弹体坐标系\n\n"
        f"![]({assets_dir}/images/page_2_image_8.png)\n\n"
        "图1-1 弹体坐标系描述的姿态角\n\n"
        f"![]({assets_dir}/images/page_4_equation_0.png)\n"
    )
    candidates = extract_document_images(markdown, upload_dir=str(upload_dir), source_id="src-1")

    assert len(candidates) == 1
    assert candidates[0].image_path == "page_2_image_8.png"
    assert candidates[0].heading == "1. 弹体坐标系"
    assert candidates[0].caption == "图1-1 弹体坐标系描述的姿态角"
    assert candidates[0].image_url == f"/api/v1/sources/src-1/assets/{assets_dir}/images/page_2_image_8.png"


@pytest.mark.asyncio
async def test_lancedb_image_index_search_reprocess_and_delete_sync(tmp_path: Path):
    data_dir = str(tmp_path / "engine")
    upload_dir = tmp_path / "uploads"
    assets_dir = "book.pdf.parsed.mineru-v1.assets"

    fixtures = (
        ("src-1", "page_2_image_8.png"),
        ("src-1", "page_3_image_5.png"),
        ("src-2", "page_9_image_1.png"),
    )
    for sid, fname in fixtures:
        target = upload_dir / sid / assets_dir / "images" / fname
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_make_png(300, 200))

    adapter = _FakeMultimodalAdapter(
        {
            "姿态角": [1.0, 0.0, 0.0, 0.0],
            "速度坐标系": [0.0, 1.0, 0.0, 0.0],
            "发动机": [0.0, 0.0, 1.0, 0.0],
        }
    )

    md_doc1 = (
        "## 坐标系\n\n"
        f"![]({assets_dir}/images/page_2_image_8.png)\n图1-1 弹体坐标系描述的姿态角\n\n"
        f"![]({assets_dir}/images/page_3_image_5.png)\n图1-3 弹体坐标系与速度坐标系\n"
    )
    md_doc2 = f"## 动力\n\n![]({assets_dir}/images/page_9_image_1.png)\n图2-1 发动机结构\n"

    assert (
        await index_document_images(
            data_dir=data_dir,
            upload_dir=str(upload_dir),
            source_id="src-1",
            document_id="doc-1",
            markdown=md_doc1,
            adapter=adapter,
        )
        == 2
    )
    assert (
        await index_document_images(
            data_dir=data_dir,
            upload_dir=str(upload_dir),
            source_id="src-2",
            document_id="doc-2",
            markdown=md_doc2,
            adapter=adapter,
        )
        == 1
    )

    # 独立图片通道检索 + source_ids 过滤
    hits = await search_images(data_dir, [0.99, 0.1, 0.0, 0.0], source_ids=["src-1"], top_k=2)
    assert len(hits) == 2
    assert hits[0].document_id == "doc-1"
    assert "page_2_image_8.png" in hits[0].image_url
    assert hits[0].score > hits[1].score

    # 重处理 doc-1：旧记录应被替换，不产生重复脏数据
    md_doc1_v2 = f"## 坐标系\n\n![]({assets_dir}/images/page_2_image_8.png)\n图1-1 弹体坐标系描述的姿态角\n"
    assert (
        await index_document_images(
            data_dir=data_dir,
            upload_dir=str(upload_dir),
            source_id="src-1",
            document_id="doc-1",
            markdown=md_doc1_v2,
            adapter=adapter,
        )
        == 1
    )
    hits_after_reprocess = await search_images(data_dir, [1.0, 0.0, 0.0, 0.0], source_ids=["src-1"], top_k=5)
    assert len(hits_after_reprocess) == 1

    # 删除文档同步清理
    delete_by_document(data_dir, "doc-1")
    assert await search_images(data_dir, [1.0, 0.0, 0.0, 0.0], source_ids=["src-1"], top_k=5) == []
    assert len(await search_images(data_dir, [0.0, 0.0, 1.0, 0.0], source_ids=["src-2"], top_k=5)) == 1

    # 删除信源同步清理
    delete_by_source(data_dir, "src-2")
    assert await search_images(data_dir, [0.0, 0.0, 1.0, 0.0], top_k=5) == []


def test_search_request_accepts_query_or_image_attachment():
    assert SearchRequest(query="弹体坐标系").query == "弹体坐标系"
    assert SearchRequest(image_attachment_id="abc123.jpg").image_attachment_id == "abc123.jpg"
    assert GlobalSearchRequest(image_attachment_id="abc123.jpg", image_top_k=3).image_top_k == 3
    with pytest.raises(PydanticValidationError):
        SearchRequest(query="   ")
    with pytest.raises(PydanticValidationError):
        GlobalSearchRequest(query="")


@pytest.mark.asyncio
async def test_image_vectors_isolate_candidate_generation_and_dimensions(tmp_path: Path):
    from uuid import uuid4

    data_dir = str(tmp_path / "engine")
    upload_dir = tmp_path / "uploads"
    assets_dir = "book.pdf.parsed.mineru-v1.assets"
    target_img = upload_dir / "src-1" / assets_dir / "images" / "page_2_image_8.png"
    target_img.parent.mkdir(parents=True, exist_ok=True)
    target_img.write_bytes(_make_png(300, 200))
    markdown = f"## 坐标系\n\n![]({assets_dir}/images/page_2_image_8.png)\n图1-1 姿态角\n"

    old_adapter = _FakeMultimodalAdapter({"姿态角": [1.0, 0.0, 0.0, 0.0]})
    new_adapter = _FakeMultimodalAdapter({"姿态角": [0.0, 1.0, 0.0, 0.0, 0.0, 0.0]})
    new_generation = uuid4().hex

    assert (
        await index_document_images(
            data_dir=data_dir,
            upload_dir=str(upload_dir),
            source_id="src-1",
            document_id="doc-1",
            markdown=markdown,
            adapter=old_adapter,
            publication_id="pub-1",
            generation=None,
        )
        == 1
    )
    assert (
        await index_document_images(
            data_dir=data_dir,
            upload_dir=str(upload_dir),
            source_id="src-1",
            document_id="doc-1",
            markdown=markdown,
            adapter=new_adapter,
            publication_id="pub-1",
            generation=new_generation,
        )
        == 1
    )

    old_hits = await search_images(data_dir, [1.0, 0.0, 0.0, 0.0], generation=None, top_k=3)
    new_hits = await search_images(data_dir, [0.0, 1.0, 0.0, 0.0, 0.0, 0.0], generation=new_generation, top_k=3)
    assert len(old_hits) == 1 and old_hits[0].image_url.endswith("?publication=pub-1")
    assert len(new_hits) == 1 and new_hits[0].image_url.endswith("?publication=pub-1")
    assert new_hits[0].publication_id == "pub-1"
    assert new_hits[0].score > 0.99


@pytest.mark.asyncio
async def test_embedding_reset_rebuilds_images_into_candidate_generation(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from sag_api.db.base import Base
    from sag_api.db.models import Document, Source
    from sag_api.enums import DocumentStatus
    from sag_api.sag import image_vectors
    from sag_api.services.image_rebuild import plan_images, rebuild_images

    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reset_img.db'}")
    async with db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(db, expire_on_commit=False)

    data_dir = str(tmp_path / "engine")
    upload_dir = tmp_path / "uploads"
    assets_dir = "doc-1_book.pdf.parsed.mineru-v1.assets"
    img = upload_dir / "src-1" / assets_dir / "images" / "page_2_image_8.png"
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(_make_png(300, 200))
    markdown = f"## 坐标系\n\n![]({assets_dir}/images/page_2_image_8.png)\n图1-1 姿态角\n"

    (upload_dir / "src-1" / "doc-1_book.pdf.parsed.mineru-v1.md").write_text(markdown, encoding="utf-8")
    fake_adapter = _FakeMultimodalAdapter({"姿态角": [1.0, 0.0, 0.0, 0.0]})

    try:
        async with sessions() as session:
            source = Source(id="src-1", name="导弹", sag_source_config_id="cfg-1")
            session.add(source)
            await session.flush()
            session.add(
                Document(
                    id="doc-1",
                    source_id="src-1",
                    sag_source_id="pub-1",
                    status=DocumentStatus.READY,
                    filename="book.pdf",
                    storage_path=str(upload_dir / "src-1" / "doc-1_book.pdf"),
                )
            )
            await session.commit()

            generation = uuid4().hex
            vl_target = Settings(
                _env_file=None,
                data_dir=data_dir,
                upload_dir=str(upload_dir),
                embedding_model="qwen3-vl-embedding",
                embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                embedding_api_key="sk-test",
                embedding_dimensions=4,
            )
            text_target = Settings(
                _env_file=None,
                data_dir=data_dir,
                upload_dir=str(upload_dir),
                embedding_model="Qwen/Qwen3-Embedding-4B",
                embedding_dimensions=4,
            )
            manager = SimpleNamespace(
                settings=vl_target,
                get_document_markdown=AsyncMock(return_value=markdown),
            )

            assert not (await plan_images(session, manager, [source], text_target, generation)).documents
            monkeypatch.setattr(image_vectors, "build_multimodal_embedding_adapter", lambda _s: fake_adapter)
            plan = await plan_images(session, manager, [source], vl_target, generation)
            assert plan.summary.image_pending == 1
            await rebuild_images(
                session, manager, vl_target, generation, plan, repair_only=False, checkpoint=AsyncMock(),
            )
            assert not plan.summary.image_failures
            manager.get_document_markdown.assert_not_awaited()

            hits = await search_images(data_dir, [1.0, 0.0, 0.0, 0.0], source_ids=["src-1"], generation=generation)
            assert len(hits) == 1
            assert hits[0].image_url.endswith("?publication=pub-1")
            assert await search_images(data_dir, [1.0, 0.0, 0.0, 0.0], source_ids=["src-1"], generation=None) == []
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_search_context_tool_uses_image_attachment(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sag_api.core.config import Settings
    from sag_api.sag import RetrievedSection, SearchOutcome
    from sag_api.tools.base import ToolContext
    from sag_api.tools.builtin import SearchContextTool

    data_dir = str(tmp_path / "engine")
    upload_dir = tmp_path / "uploads"
    assets_dir = "book.pdf.parsed.mineru-v1.assets"
    target_img = upload_dir / "src-1" / assets_dir / "images" / "page_2_image_8.png"
    target_img.parent.mkdir(parents=True, exist_ok=True)
    target_img.write_bytes(_make_png(300, 200))
    query_img = tmp_path / "query.png"
    query_img.write_bytes(_make_png(200, 150))

    markdown = f"## 坐标系\n\n![]({assets_dir}/images/page_2_image_8.png)\n图1-1 弹体坐标系姿态角\n"
    adapter = _FakeMultimodalAdapter({"姿态角": [1.0, 0.0, 0.0, 0.0]})
    assert (
        await index_document_images(
            data_dir=data_dir,
            upload_dir=str(upload_dir),
            source_id="src-1",
            document_id="doc-1",
            markdown=markdown,
            adapter=adapter,
            publication_id="pub-1",
        )
        == 1
    )

    runtime_settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        upload_dir=str(upload_dir),
        embedding_model="qwen3-vl-embedding",
        embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        embedding_api_key="sk-test",
        embedding_dimensions=4,
    )
    monkeypatch.setattr(
        "sag_api.sag.image_vectors.embed_query_vector",
        AsyncMock(return_value=[1.0, 0.0, 0.0, 0.0]),
    )
    monkeypatch.setattr(
        "sag_api.tools.builtin.published_document_inputs",
        AsyncMock(return_value={"cfg-1": ("pub-1",)}),
    )

    section = RetrievedSection(
        chunk_id="chunk-1",
        heading="坐标系",
        content="弹体坐标系用于描述导弹的俯仰角、偏航角和滚转角。",
        score=0.88,
        rank=1,
        source_config_id="cfg-1",
        source_id="pub-1",
    )
    fake_search = SimpleNamespace(
        search_chunk_vectors_by_vector=AsyncMock(
            return_value=SearchOutcome(query="", sections=[section], stats={"candidates": 1})
        )
    )
    engine_manager = SimpleNamespace(_settings=runtime_settings, _search=fake_search)
    source = SimpleNamespace(id="src-1", name="导弹总体设计", sag_source_config_id="cfg-1")
    ctx = ToolContext(
        engine_manager=engine_manager,
        sources=[source],
        attachments=[{"id": "q1.png", "media_type": "image/png", "path": str(query_img)}],
    )

    result = await SearchContextTool().invoke({"query": ""}, ctx)
    assert "弹体坐标系" in result.content
    assert "【相关知识库图片（多模态检索）】" in result.content
    assert "page_2_image_8.png?publication=pub-1" in result.content
    assert len(result.citations) == 1


def test_extract_document_images_uses_reprocess_candidate_parent(tmp_path: Path):
    upload_dir = tmp_path / "uploads"
    source_root = upload_dir / "src-1"
    candidate_parent = source_root / ".document-candidates" / "doc-1" / "job-1"
    assets_dir = "book.pdf.parsed.mineru-v1.assets"
    image = candidate_parent / assets_dir / "images" / "figure.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(_make_png(300, 200))

    candidates = extract_document_images(
        f"![]({assets_dir}/images/figure.png)",
        upload_dir=str(upload_dir),
        source_id="src-1",
        publication_id="pub-2",
        published_parent=candidate_parent,
    )

    assert len(candidates) == 1
    assert candidates[0].file_path == str(image)
    assert candidates[0].image_url.endswith("?publication=pub-2")


@pytest.mark.asyncio
async def test_reset_images_ignore_source_data_dir_override(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from sag_api.db.base import Base
    from sag_api.db.models import Document, Source
    from sag_api.enums import DocumentStatus
    from sag_api.sag import image_vectors
    from sag_api.services.image_rebuild import plan_images, rebuild_images

    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'active-dir.db'}")
    async with db.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(db, expire_on_commit=False)
    configured = tmp_path / "configured"
    active = tmp_path / "active"
    source_override = tmp_path / "source-override"
    upload_dir = tmp_path / "uploads"
    assets_dir = "doc-1_book.pdf.parsed.mineru-v1.assets"
    image = upload_dir / "src-1" / assets_dir / "images" / "figure.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(_make_png(300, 200))
    markdown = f"![]({assets_dir}/images/figure.png)"
    (upload_dir / "src-1" / "doc-1_book.pdf.parsed.mineru-v1.md").write_text(markdown, encoding="utf-8")
    target = Settings(
        _env_file=None,
        data_dir=str(configured),
        upload_dir=str(upload_dir),
        embedding_model="qwen3-vl-embedding",
        embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        embedding_api_key="sk-test",
        embedding_dimensions=4,
    )
    target.activate_data_dir(active)
    adapter = _FakeMultimodalAdapter({"": [1.0, 0.0, 0.0, 0.0]})
    monkeypatch.setattr(image_vectors, "build_multimodal_embedding_adapter", lambda _settings: adapter)
    manager = SimpleNamespace(settings=target, get_document_markdown=AsyncMock(return_value=markdown))

    try:
        async with sessions() as session:
            source = Source(
                id="src-1",
                name="Manual",
                sag_source_config_id="cfg-1",
                config={"engine": {"data_dir": str(source_override)}},
            )
            session.add(source)
            await session.flush()
            session.add(Document(
                id="doc-1", source_id="src-1", sag_source_id="pub-1",
                status=DocumentStatus.READY, filename="book.pdf",
                storage_path=str(upload_dir / "src-1" / "doc-1_book.pdf"),
            ))
            await session.commit()
            generation = uuid4().hex
            plan = await plan_images(session, manager, [source], target, generation)
            await rebuild_images(session, manager, target, generation, plan, repair_only=False, checkpoint=AsyncMock())
            assert not plan.summary.image_failures

        hits = await search_images(str(active), [1.0, 0.0, 0.0, 0.0], generation=generation)
        assert len(hits) == 1
        assert await search_images(str(configured), [1.0, 0.0, 0.0, 0.0], generation=generation) == []
        assert await search_images(str(source_override), [1.0, 0.0, 0.0, 0.0], generation=generation) == []
    finally:
        await db.dispose()


def test_first_concurrent_image_table_creation_keeps_both_documents(tmp_path: Path, monkeypatch):
    from sag_api.sag import image_index_store as store

    data_dir = str(tmp_path / "engine")
    barrier = Barrier(2)
    original_table_names = store._table_names

    def synchronized_table_names(db):
        names = original_table_names(db)
        if store.IMAGE_TABLE_NAME not in names:
            barrier.wait(timeout=5)
        return names

    monkeypatch.setattr(store, "_table_names", synchronized_table_names)

    def write(document_id: str):
        row = {
            "id": f"{document_id}:figure.png",
            "source_id": "src-1",
            "document_id": document_id,
            "assets_dir": "book.assets",
            "image_path": "figure.png",
            "image_url": f"/api/v1/sources/src-1/assets/book.assets/images/figure.png?publication={document_id}",
            "caption": "Figure",
            "heading": "Manual",
            "vector": [1.0, 0.0, 0.0, 0.0],
        }
        store.merge_image_rows(data_dir, None, "src-1", document_id, document_id, 4, [row], replace=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, ["doc-1", "doc-2"]))

    db = store._open_lancedb(data_dir)
    assert db.open_table(store.IMAGE_TABLE_NAME).count_rows() == 2


def test_image_hits_are_filtered_by_current_publication():
    from sag_api.sag.image_vectors import ImageSearchHit
    from sag_api.services.retrieval_service import filter_images_by_publication

    source = SimpleNamespace(id="src", name="Manual", sag_source_config_id="cfg")
    hits = [
        ImageSearchHit(
            id="old", source_id="src", document_id="doc-old",
            image_url="/api/v1/sources/src/assets/book.assets/images/old.png?publication=old",
            caption="Old", heading="Manual", score=0.9, publication_id="old",
        ),
        ImageSearchHit(
            id="new", source_id="src", document_id="doc-new",
            image_url="/api/v1/sources/src/assets/book.assets/images/new.png?publication=new",
            caption="New", heading="Manual", score=0.8, publication_id="new",
        ),
    ]

    visible = filter_images_by_publication(hits, [source], {"cfg": ("new",)})

    assert [hit.id for hit in visible] == ["new"]


@pytest.mark.asyncio
async def test_global_search_discards_images_when_publication_changes(monkeypatch):
    from sag_api.api.v1 import search as search_routes
    from sag_api.schemas.search import GlobalSearchRequest, ImageHitOut

    source = SimpleNamespace(id="src", name="Manual", sag_source_config_id="cfg")
    old_image = ImageHitOut(
        id="old", source_id="src", source_name="Manual", document_id="doc",
        image_url="/api/v1/sources/src/assets/book.assets/images/old.png?publication=old",
        caption="Old", heading="Manual", score=0.9,
    )
    section = RetrievedSection(
        chunk_id="chunk-old", heading="Old", content="Old evidence", score=0.9,
        rank=1, source_config_id="cfg", source_id="old",
    )
    monkeypatch.setattr(search_routes, "search_source_candidates", AsyncMock(return_value=[source]))
    monkeypatch.setattr(
        search_routes,
        "published_document_inputs",
        AsyncMock(side_effect=[{"cfg": ("old",)}, {"cfg": ("new",)}]),
    )
    monkeypatch.setattr(
        search_routes,
        "_recall_images",
        AsyncMock(return_value=([old_image], [1.0, 0.0])),
    )
    monkeypatch.setattr(
        search_routes,
        "_retrieve_search_evidence",
        AsyncMock(return_value=(SearchOutcome(query="q", sections=[section], stats={}), {}, False)),
    )
    monkeypatch.setattr(
        search_routes,
        "_event_graph_fields",
        AsyncMock(return_value={"events": [], "entities": [], "relations": []}),
    )
    session = AsyncMock()
    body = GlobalSearchRequest(query="q", source_ids=["src"], image_attachment_id="query.png")

    prepared = await search_routes._prepare_global_search(session, SimpleNamespace(), body)

    assert prepared.response.sections == []
    assert prepared.response.images == []
