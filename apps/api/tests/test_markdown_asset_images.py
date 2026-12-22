"""文档解析缓存图片（*.assets/images/*）的路径重写与安全读取测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest

from sag_api.parsing.mineru_artifacts import (
    iter_asset_image_references,
    references_asset_directory,
    resolve_source_asset_image,
    rewrite_api_image_links,
    rewrite_image_links,
)
from sag_api.sag import RetrievedSection, SearchOutcome
from sag_api.tools import builtin
from sag_api.tools.base import ToolContext


@pytest.mark.parametrize("filename", ["报告 (1).pdf", "报告（1）.pdf", "报告.pdf"])
def test_rewrite_api_image_links_handles_chinese_parens_spaces_and_html(filename):
    assets = f"fbc3_{filename}.parsed.mineru-v1-standard-auto.assets"
    cached_target = f"{assets.replace(' ', '%20')}/images/page_2_image_8.jpg"
    markdown = (
        f'![图1-1]({cached_target} "caption")\n\n'
        f"![图2](<{assets}/images/nested(a(b)).jpg>)\n"
        '<table><tr><td><img src="my%20doc.pdf.parsed.mineru-v1.assets/images/sub/fig_1.png"></td></tr></table>\n\n'
        "![ext](https://example.com/a.png)\n"
        "![already](/api/v1/sources/s1/assets/a.assets/images/b.jpg)\n"
        "![bad](../secret.assets/images/a.jpg)\n"
        "![non_asset](plain_dir/images/a.jpg)\n"
        "plain text: ignored.assets/images/a.jpg\n"
    )

    assert rewrite_image_links("![](images/page_2_image_8.jpg)", assets, {"images/page_2_image_8.jpg": b""}) == (
        f"![]({cached_target})"
    )
    assert references_asset_directory(markdown, assets)
    assert references_asset_directory(markdown, "my doc.pdf.parsed.mineru-v1.assets")
    assert not references_asset_directory(markdown, "ignored.assets")
    rewritten = rewrite_api_image_links(markdown, "src-123")

    images_url = f"/api/v1/sources/src-123/assets/{quote(assets, safe='')}/images"
    assert f'![图1-1]({images_url}/page_2_image_8.jpg "caption")' in rewritten
    assert f"![图2](<{images_url}/nested%28a%28b%29%29.jpg>)" in rewritten
    assert (
        '<img src="/api/v1/sources/src-123/assets/my%20doc.pdf.parsed.mineru-v1.assets/images/sub/fig_1.png">'
        in rewritten
    )
    assert "![ext](https://example.com/a.png)" in rewritten
    assert "![already](/api/v1/sources/s1/assets/a.assets/images/b.jpg)" in rewritten
    assert "![bad](../secret.assets/images/a.jpg)" in rewritten
    assert "![non_asset](plain_dir/images/a.jpg)" in rewritten


def test_published_image_split_across_chunks_is_rejoined_only_for_display():
    assets = "book(1).pdf.parsed.mineru-v1-standard-auto.assets"
    path = f"{assets}/images/page_3_image_3.jpg"
    split = f"!\n\n[]({path})"
    untouched = (
        f"Text{split}\n\n```md\n{split}\n```\n"
        f"!\n\n[]({assets}/images/../private.jpg)\n"
        "!\n\n[](https://example.org/image.jpg)\n"
        f"!\n\n[]({path}"
    )
    markdown = f"Chapter\n\n{split}\n\n{untouched}"
    url = f"/api/v1/sources/src/assets/{quote(assets, safe='')}/images/page_3_image_3.jpg?publication=pub"

    rendered = rewrite_api_image_links(markdown, "src", "pub")
    assert rendered == f"Chapter\n\n\n\n![]({url})\n\n{untouched}"
    assert rewrite_api_image_links(markdown, "src") == markdown
    assert next(iter_asset_image_references(split)).parts is None


def test_resolve_source_asset_image_enforces_confinement_and_extensions(tmp_path):
    upload_dir = tmp_path / "uploads"
    assets_dir = "doc.pdf.parsed.mineru-v1.assets"
    img = upload_dir / "src-1" / assets_dir / "images" / "page_1.jpg"
    img.parent.mkdir(parents=True)
    img.write_bytes(b"jpeg-bytes")

    secret = upload_dir / "src-1" / assets_dir / "middle.json"
    secret.write_text("{}", encoding="utf-8")

    outside = upload_dir / "src-2" / assets_dir / "images" / "other.jpg"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"other-bytes")

    resolved = resolve_source_asset_image(str(upload_dir), "src-1", assets_dir, "page_1.jpg")
    assert resolved is not None and resolved.endswith("page_1.jpg")

    # 越界、非 .assets 目录、非图片后缀全部拒绝
    assert resolve_source_asset_image(str(upload_dir), "src-1", assets_dir, "../middle.json") is None
    assert resolve_source_asset_image(str(upload_dir), "src-1", assets_dir, "../../../../other.jpg") is None
    assert resolve_source_asset_image(str(upload_dir), "src-1", "not_assets", "page_1.jpg") is None
    assert resolve_source_asset_image(str(upload_dir), "../src-2", assets_dir, "other.jpg") is None
    assert resolve_source_asset_image(str(upload_dir), "src-1", assets_dir, "missing.jpg") is None


async def test_search_context_rewrites_asset_image_links_for_agent(monkeypatch, publication_source):
    source = await publication_source("知识库", "cfg-1", "published-input")
    section = RetrievedSection(
        source_config_id="cfg-1",
        source_id="published-input",
        chunk_id="chk-1",
        heading="1.2.1 坐标系",
        content="如图：\n\n![](doc.pdf.parsed.mineru-v1.assets/images/page_2_image_8.jpg)\n",
    )
    outcome = SearchOutcome(query="图", sections=[section])
    monkeypatch.setattr(builtin, "retrieve_relevant_sections", AsyncMock(return_value=outcome))
    result = await builtin.SearchContextTool().invoke(
        {"query": "图"},
        ToolContext(engine_manager=SimpleNamespace(), sources=[source], persona={"search_strategy": "multi_jev"}),
    )
    expected = f"/api/v1/sources/{source.id}/assets/doc.pdf.parsed.mineru-v1.assets/images/page_2_image_8.jpg"
    assert f"![]({expected}?publication=published-input)" in result.content
