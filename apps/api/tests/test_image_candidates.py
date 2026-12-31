"""Coverage for local image references shared by publication and vector rebuilds."""

from urllib.parse import quote

import pytest

from sag_api.parsing.mineru_artifacts import rewrite_api_image_links, rewrite_image_links
from sag_api.sag.image_candidates import scan_document_images
from sag_api.sag.image_vectors import image_fingerprints
from tests.test_image_vectors import _FakeMultimodalAdapter, _make_png


def test_fenced_examples_do_not_change_image_embedding_context(tmp_path):
    images = tmp_path / "src" / "parsed.book.assets" / "images"
    images.mkdir(parents=True)
    (images / "fig.png").write_bytes(_make_png(200, 200))
    image = "![图 1 载荷曲线](parsed.book.assets/images/fig.png)\n"
    example = "~~~py\n# 清理缓存\n图 2 示例\n~~~\n"

    def context(body, caption="图 1 载荷曲线"):
        scan = scan_document_images("## 载荷试验\n" + body, upload_dir=str(tmp_path), source_id="src")
        [item] = scan.candidates
        assert (item.heading, item.caption) == ("载荷试验", caption)
        return image_fingerprints(scan, _FakeMultimodalAdapter({}))

    assert context(image) == context(example + image) == context(image + example)
    context(image + example + "图 1 真实说明\n", "图 1 真实说明")
    context(image + "![载荷 [kN]](https://example.org/other.png)")


def test_markdown_and_html_share_cache_paths_context_and_deduplication(tmp_path):
    assets = "报告 (1).pdf.parsed.mineru-v1.assets"
    images = tmp_path / "src" / assets / "images"
    (images / "sub").mkdir(parents=True)
    files = {f"images/{name}": _make_png(200, 160) for name in ("a.png", "sub/嵌套(a(b)).png", "c.png")}
    for name, data in files.items():
        (images.parent / name).write_bytes(data)
    markdown = rewrite_image_links(
        '## 装配\n![alt](images/a.png "title")\n\n图 1 装配图\n'
        "## 细节\n<table><tr><td><img alt='A &amp; B' src='images/sub/嵌套(a(b)).png'>"
        '<IMG SRC = "images/c.png" ALT="C"></td></tr></table>\n'
        "![](images/a.png)\n<img src=images/c.png alt=C>",
        assets,
        files,
    )
    scan = scan_document_images(
        markdown, upload_dir=str(tmp_path), source_id="src", publication_id="pub 1", expected_assets_dir=assets,
    )
    assert scan.complete
    assert (scan.references_found, scan.duplicates) == (5, 2)
    assert [(c.image_path, c.heading, c.caption) for c in scan.candidates] == [
        ("a.png", "装配", "图 1 装配图"),
        ("sub/嵌套(a(b)).png", "细节", "A & B"),
        ("c.png", "细节", "C"),
    ]
    rendered = rewrite_api_image_links(markdown, "src", "pub 1")
    for candidate in scan.candidates:
        assert candidate.image_url in rendered
        assert candidate.image_url.endswith("?publication=pub%201")
        assert candidate.read_bytes() == files[f"images/{candidate.image_path}"]


def test_legacy_spelling_reads_only_the_confirmed_sidecar(tmp_path):
    assets = "报告%41 旧).pdf.parsed.v1.assets"
    alias = assets.replace("%41", "A")
    images = tmp_path / "src" / assets / "images"
    images.mkdir(parents=True)
    (images / "a.png").write_bytes(_make_png(200, 120))
    sibling = tmp_path / "src" / alias / "images"
    sibling.mkdir(parents=True)
    (sibling / "other.png").write_bytes(_make_png(200, 120))
    escaped = assets.replace("%", r"\%")
    markdown = (
        f"![旧图]({assets.replace(' ', '%20')}/images/a.png '旧标题')\n"
        f"![](<{escaped}/images/a.png>)\n"
        f"![]({quote(alias)}/images/other.png)"
    )
    scan = scan_document_images(markdown, upload_dir=str(tmp_path), source_id="src", expected_assets_dir=assets)
    assert not scan.complete
    assert (scan.references_found, scan.duplicates, scan.missing_files) == (3, 1, 1)
    candidate, = scan.candidates
    assert candidate.file_path == str(images / "a.png")
    assert candidate.caption == "旧图"
    assert quote(assets) in candidate.image_url


def test_filtered_and_non_asset_references_are_complete(tmp_path):
    images = tmp_path / "src" / "doc.assets" / "images"
    images.mkdir(parents=True)
    (images / "tiny.png").write_bytes(_make_png(24, 20))
    (images / "formula.png").write_bytes(_make_png(200, 120))
    ignored = (
        "普通文本 doc.assets/images/a.png\n"
        "![](https://example.org/doc.assets/images/a.png)\n![](/api/v1/assets/doc.assets/images/a.png)\n"
        "\\![](doc.assets/images/a.png)\n`![](doc.assets/images/a.png)`\n"
        "```md\n![](doc.assets/images/a.png)\n```\n"
        "~~~html\n<img src='doc.assets/images/a.png'>\n~~~\n"
        "<code><img src='doc.assets/images/a.png'></code>\n<!-- ![](doc.assets/images/a.png) -->"
    )
    scan = scan_document_images(ignored, upload_dir=str(tmp_path), source_id="src")
    assert scan.complete and scan.references_found == 0
    assert rewrite_api_image_links(ignored, "src") == ignored
    scan = scan_document_images(
        "![](doc.assets/images/tiny.png)\n![](doc.assets/images/formula.png)",
        upload_dir=str(tmp_path), source_id="src",
    )
    assert scan.complete and not scan.candidates and scan.filtered == 2


def test_local_failures_cannot_be_mistaken_for_an_imageless_document(tmp_path):
    images = tmp_path / "src" / "doc.assets" / "images"
    images.mkdir(parents=True)
    (images / "corrupt.png").write_bytes(b"broken")
    sibling = tmp_path / "src" / "other.assets" / "images"
    sibling.mkdir(parents=True)
    (sibling / "a.png").write_bytes(_make_png(200, 120))
    scan = scan_document_images(
        "![](doc.assets/images/missing.png)\n![](doc.assets/images/corrupt.png)\n"
        "![](doc.assets/images/%2e%2e/outside.png)\n![](other.assets/images/a.png)\n"
        "![](doc.assets/images/%FF.png)\n![](doc.assets/images/partial.png\n"
        "!\n\n[](doc.assets/images/split.png)\n![](images/raw.png)\n![](\n\ndoc.assets/images/another.png)\n"
        "![图]\n\n(doc.assets/images/broken.png)",
        upload_dir=str(tmp_path), source_id="src", expected_assets_dir="doc.assets",
    )
    assert not scan.complete and not scan.candidates
    assert (scan.references_found, scan.missing_files, scan.invalid_paths) == (10, 1, 9)


def test_hard_link_cannot_redirect_to_another_document(tmp_path):
    link = tmp_path / "src" / "doc.assets" / "images" / "a.png"
    link.parent.mkdir(parents=True)
    link.write_bytes(_make_png(200, 120))
    markdown = "![](doc.assets/images/a.png)"
    candidate, = scan_document_images(markdown, upload_dir=str(tmp_path), source_id="src").candidates
    try:
        (tmp_path / "secret.png").hardlink_to(link)
    except OSError:
        pytest.skip("hard links unavailable")
    with pytest.raises(OSError):
        candidate.read_bytes()
    scan = scan_document_images(markdown, upload_dir=str(tmp_path), source_id="src")
    assert scan.invalid_paths == 1 and not scan.complete and not scan.candidates
