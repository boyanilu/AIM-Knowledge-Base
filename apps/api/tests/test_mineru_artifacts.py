"""MinerU 结果包 sidecar：图片、content_list / middle_json、标题层级与页码。"""

from __future__ import annotations

import io
import json
import os
import zipfile
from typing import Any

import pytest

from sag_api.core.config import Settings
from sag_api.parsing import service
from sag_api.parsing.formulas import display_formulas, formula_excerpt, formula_image_path, formula_labels
from sag_api.parsing.mineru import _markdown_from_zip
from sag_api.parsing.mineru_artifacts import (
    MinerUResult,
    assets_dir_for,
    markdown_image_paths,
    result_from_zip,
    rewrite_image_links,
    write_assets,
)

PNG = b"\x89PNG\r\n\x1a\nfake-image"


@pytest.mark.parametrize("marker", ["~", "`"])
def test_image_inputs_and_formulas_share_fence_boundaries(tmp_path, marker):
    opened = f"{marker * 3}md\r\n![sample](images/example.png)\r\n$$example$$\r\n"
    tail = "\r\n![plot](images/real.png)\r\n$$z$$\r\n"
    other = "~~~" if marker == "`" else "```"
    for closing in (marker * 3, "  " + marker * 5 + "  ", marker * 2, marker * 3 + "md", other, ""):
        text = opened + closing + tail
        closed = closing.strip() in {marker * 3, marker * 5}
        refs = list(markdown_image_paths(text, tmp_path / "original.md"))
        assert {ref.relative.as_posix() for ref in refs} == ({"images/real.png"} if closed else set())
        assert display_formulas(text) == (["z"] if closed else [])


def test_formula_window_drops_clipped_pairs_and_preserves_repeated_ordinals():
    text = "$$x$$\n~~~md\n$$example$$\n~~~~\n$$first$$\n$$x$$\n$$last$$"
    excerpt, indices = formula_excerpt(text, text.index("first"), text.index("last"))
    assert display_formulas(excerpt) == ["x"]
    assert indices == (3,)
    # Stripping the opening fence can make code look like an equation in an excerpt.
    _, indices = formula_excerpt(text, text.index("$$example"), text.index("~~~~"))
    assert indices == (None,)


def test_repeated_formula_cannot_borrow_a_crop_from_a_partial_fallback(tmp_path):
    formulas = ["a", "b", "a"]
    blocks = [
        {"type": "equation", "content": value, "image_path": f"images/{index}.jpg"}
        for index, value in enumerate(formulas, 1)
    ]
    (tmp_path / "content_list.json").write_text(json.dumps([*blocks[:2], {**blocks[-1], "image_path": ""}]))
    fallback = tmp_path / "middle.json"
    fallback.write_text(json.dumps({"pages": [{"blocks": blocks[:2]}]}))
    assert formula_image_path(tmp_path, formulas, 1) == "1.jpg"
    assert formula_image_path(tmp_path, formulas, 3) is None
    assert formula_image_path(tmp_path, ["b", "a"], 2) is None
    fallback.write_text(json.dumps({"pages": [{"blocks": blocks}]}))
    assert formula_image_path(tmp_path, formulas, 3) == "3.jpg"


def test_formula_crops_follow_the_cited_sequence_not_the_first_ocr_match(tmp_path):
    text = "Inline $x$ `$$code$$`\n$$\na\n$$$$\nb\\tag{2}\n$$"
    formulas = display_formulas(text)
    assert formulas == ["a", r"b\tag{2}"] and formula_labels(text) == ["a", "2"]
    blocks = [
        {"type": "equation", "content": value, "image_path": f"images/{i}.jpg"}
        for i, value in enumerate(["a", "c", *formulas])
    ]
    (tmp_path / "middle.json").write_text(json.dumps({"pages": [{"blocks": blocks}]}))
    assert formula_image_path(tmp_path, formulas, 1) == "2.jpg"
    assert formula_image_path(tmp_path, ["a"], 1) is None
    assert formula_image_path(tmp_path, ["unrelated"], 1) is None
    (tmp_path / "middle.json").write_text("{broken")
    (tmp_path / "content_list.json").write_text(json.dumps([
        {"type": "equation", "text": "$$\na\n$$", "img_path": "images/hash.jpg"},
    ]))
    assert formula_image_path(tmp_path, formulas, 1) == "hash.jpg"
    span = {"type": "interline_equation", "content": "z", "image_path": "nested.png"}
    nested = {"type": "interline_equation", "lines": [{"spans": [span]}]}
    (tmp_path / "middle.json").write_text(json.dumps({"pdf_info": [{"para_blocks": [nested]}]}))
    assert formula_image_path(tmp_path, ["z"], 1) == "nested.png"
    (tmp_path / "structured_content.json").write_text(json.dumps({"pages": [{"blocks": blocks}]}))
    assert formula_image_path(tmp_path, ["a"], 1) is None  # Avoid a partial content_list fallback.


def _zip(entries: dict[str, bytes | str]) -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return target.getvalue()


def _v1_middle_json() -> str:
    # 结构取自 MinerU 4.0 自部署服务（flash tier）真实返回的 middle_json.json。
    def title(kind: str, text: str, level: int, index: int) -> dict[str, Any]:
        return {
            "type": kind,
            "index": index,
            "content": [{"type": "text", "content": text}],
            "level": level,
        }

    return json.dumps(
        {
            "schema": "docvortex.middle",
            "pages": [
                {
                    "page_idx": 0,
                    "blocks": [
                        title("doc_title", "Annual Report 2026", 1, 0),
                        title("paragraph_title", "1 Introduction", 2, 1),
                        {"type": "text", "index": 2, "content": [{"type": "text", "content": "body"}]},
                    ],
                },
                {
                    "page_idx": 1,
                    "blocks": [
                        title("paragraph_title", "2 Results", 2, 0),
                        title("paragraph_title", "2.1 Discussion", 3, 1),
                    ],
                },
            ],
        }
    )


def test_v1_zip_keeps_images_structured_outputs_and_headings():
    result = result_from_zip(
        _zip(
            {
                "markdown.md": "# Annual Report 2026\n\n![](images/page_1_image_1.jpg)\n",
                "middle_json.json": _v1_middle_json(),
                "structured_content.json": "{}",
                "model_output.json": "{}",
                "images/page_1_image_1.jpg": PNG,
            }
        ),
        1024 * 1024,
    )

    assert result.markdown == "# Annual Report 2026\n\n![](images/page_1_image_1.jpg)\n"
    assert set(result.files) == {
        "images/page_1_image_1.jpg",
        "middle.json",
        "structured_content.json",
        "headings.json",
    }
    assert result.files["images/page_1_image_1.jpg"] == PNG
    assert json.loads(result.files["headings.json"]) == [
        {"title": "Annual Report 2026", "level": 1, "page_idx": 0},
        {"title": "1 Introduction", "level": 2, "page_idx": 0},
        {"title": "2 Results", "level": 2, "page_idx": 1},
        {"title": "2.1 Discussion", "level": 3, "page_idx": 1},
    ]


def test_v1_45_preserves_inline_references_and_webp_formula_crops(tmp_path):
    # MinerU 4.5.6 writes figure links in Markdown and equation paths in structured_content.
    reference = (
        r"Choose[\[IMG-1\]](#mineru-inline-p4-img-1) to preview."
        '\n\n<a id="mineru-inline-p4-img-1"></a>\n[IMG-1]\n\n'
    )
    equation = {"type": "equation", "content": "F = m a", "image_source": "images/page_3_equation_9.webp"}
    result = result_from_zip(
        _zip({
            "markdown.md": reference + "![](images/page_3_image_7.webp)\n\n$$\nF = m a\n$$\n",
            "structured_content.json": json.dumps({"pages": [{"page_idx": 3, "blocks": [equation]}]}),
            "images/page_3_image_7.webp": b"figure",
            "images/page_3_equation_9.webp": b"formula",
        }),
        4096,
    )
    write_assets(str(tmp_path / "doc.md"), result.files)
    markdown = rewrite_image_links(result.markdown, "doc.assets", result.files)
    assert markdown.startswith(reference + "![](doc.assets/images/page_3_image_7.webp)")
    crop = formula_image_path(tmp_path / "doc.assets", display_formulas(markdown), 1)
    assert crop == "page_3_equation_9.webp"
    assert (tmp_path / "doc.assets" / "images" / crop).read_bytes() == b"formula"


def test_paginated_pdf_maps_headings_to_source_pages_without_copying_the_pdf():
    middle = json.loads(_v1_middle_json())
    middle["pages"].append({"page_idx": 2, "blocks": [{"type": "title", "content": "Appendix"}]})
    plan = {
        "scope": "document",
        "source_page_count": 2,
        "output_page_count": 3,
        "page_mappings": [
            {"output_page_index": i, "source_page_index": source} for i, source in enumerate([0, 0, 1])
        ],
    }
    entries = {
        "paper/markdown.md": "# Report",
        "paper/pagination/source.pdf": b"%PDF",
        "paper/pagination/plan.json": json.dumps(plan),
        "paper/middle_json.json": json.dumps(middle),
    }
    result = result_from_zip(_zip(entries), 4096)
    assert set(result.files) == {"headings.json", "middle.json"}
    assert json.loads(result.files["middle.json"]) == middle
    assert [h["page_idx"] for h in json.loads(result.files["headings.json"])] == [0, 0, 0, 0, 1]

    # An internally consistent plan for fewer output pages must not shift just part of the document.
    plan.update(source_page_count=1, output_page_count=2, page_mappings=plan["page_mappings"][:2])
    entries["paper/pagination/plan.json"] = json.dumps(plan)
    result = result_from_zip(_zip(entries), 4096)
    assert [h["page_idx"] for h in json.loads(result.files["headings.json"])] == [0, 0, 1, 1, 2]


def test_legacy_zip_prefers_content_list_for_heading_levels():
    content_list = [
        {"type": "text", "text": "Paper Title", "text_level": 1, "page_idx": 0},
        {"type": "text", "text": "Plain paragraph", "page_idx": 0},
        {"type": "image", "img_path": "images/a.jpg", "page_idx": 0},
        {"type": "text", "text": "  Method \n details ", "text_level": 2, "page_idx": 3},
        {"type": "text", "text": "bogus level", "text_level": 9, "page_idx": 3},
    ]
    result = result_from_zip(
        _zip(
            {
                "paper/full.md": "# Paper Title\n",
                "paper/images/a.jpg": PNG,
                "paper/paper_content_list.json": json.dumps(content_list),
                "paper/layout.json": json.dumps({"pdf_info": []}),
                "paper/paper_origin.pdf": b"%PDF",
                "other/images/stray.jpg": PNG,
            }
        ),
        1024 * 1024,
    )

    assert set(result.files) == {
        "images/a.jpg",
        "content_list.json",
        "middle.json",
        "headings.json",
    }
    assert json.loads(result.files["headings.json"]) == [
        {"title": "Paper Title", "level": 1, "page_idx": 0},
        {"title": "Method details", "level": 2, "page_idx": 3},
    ]


def test_unsafe_and_oversized_sidecars_are_skipped_without_failing():
    # Windows 上 zipfile 写入时会规范化反斜杠，直接替换 ZIP 头中的等长文件名。
    result = result_from_zip(
        _zip(
            {
                "markdown.md": "# Title\n",
                "images/../../escape.jpg": PNG,
                "/images/abs.jpg": PNG,
                "images/sub/win.jpg": PNG,
                "images/sub/valid.jpg": PNG,
                "images/notes.txt": b"not an image",
                "images/big.jpg": b"x" * 4096,
                "images/small.jpg": PNG,
            }
        ).replace(b"images/sub/win.jpg", b"images/sub\\win.jpg"),
        2048,
    )

    assert result.markdown == "# Title\n"
    assert set(result.files) == {"images/small.jpg", "images/sub/valid.jpg"}


def test_markdown_from_zip_still_returns_markdown_only():
    assert _markdown_from_zip(_zip({"markdown.md": "# Hi", "images/a.png": PNG}), 1024) == "# Hi\n"


def test_rewrite_image_links_only_touches_saved_images():
    markdown = (
        "![](images/a.jpg)\n"
        '![fig](./images/b.png "caption")\n'
        "![](images/missing.jpg)\n"
        "![](https://example.com/images/a.jpg)\n"
        '<table><tr><td><img src="images/a.jpg" alt="x"></td></tr></table>\n'
    )
    files = {"images/a.jpg": PNG, "images/b.png": PNG}

    rewritten = rewrite_image_links(markdown, "doc.pdf.parsed.sig.assets", files)

    assert rewritten == (
        "![](doc.pdf.parsed.sig.assets/images/a.jpg)\n"
        '![fig](doc.pdf.parsed.sig.assets/images/b.png "caption")\n'
        "![](images/missing.jpg)\n"
        "![](https://example.com/images/a.jpg)\n"
        '<table><tr><td><img src="doc.pdf.parsed.sig.assets/images/a.jpg" alt="x"></td></tr></table>\n'
    )


def _settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=str(tmp_path / "engine"),
        upload_dir=str(tmp_path),
        document_parser="mineru",
        mineru_base_url="https://api.302.ai",
        mineru_api_key="sk-mineru",
    )


@pytest.mark.asyncio
async def test_prepare_document_writes_sidecars_and_resolvable_image_links(tmp_path, monkeypatch):
    calls: list[str] = []

    class FakeMinerU:
        def __init__(self, settings: Settings) -> None:
            pass

        async def parse_result(self, path: str, **_: Any) -> MinerUResult:
            calls.append(path)
            return MinerUResult(
                markdown="# Report\n\n![](images/p0.jpg)\n",
                files={"images/p0.jpg": PNG, "headings.json": b"[]"},
            )

    monkeypatch.setattr(service, "MinerUClient", FakeMinerU)
    source = tmp_path / "doc 1.pdf"
    source.write_bytes(b"%PDF")
    settings = _settings(tmp_path)

    prepared = await service.prepare_document(str(source), settings)

    assets = assets_dir_for(prepared.path)
    assert prepared.provider == "mineru"
    assert os.path.basename(assets) == "doc 1.pdf.parsed.mineru-2.5-auto.assets"
    with open(prepared.path, encoding="utf-8") as cached:
        markdown = cached.read()
    assert markdown == "# Report\n\n![](doc%201.pdf.parsed.mineru-2.5-auto.assets/images/p0.jpg)\n"
    link = markdown.split("](")[1].split(")")[0].replace("%20", " ")
    with open(os.path.join(os.path.dirname(prepared.path), link), "rb") as image:
        assert image.read() == PNG
    assert os.path.isfile(os.path.join(assets, "headings.json"))
    assert not [name for name in os.listdir(tmp_path) if name.startswith(".parsed-")]

    again = await service.prepare_document(str(source), settings)
    assert again.cached is True
    assert calls == [str(source)]

    service.remove_parsed_sidecars(str(source))
    assert not [name for name in os.listdir(tmp_path) if name.startswith("doc 1.pdf")]


@pytest.mark.asyncio
async def test_prepare_document_without_sidecars_keeps_plain_markdown(tmp_path, monkeypatch):
    class FakeMinerU:
        def __init__(self, settings: Settings) -> None:
            pass

        async def parse_result(self, path: str, **_: Any) -> MinerUResult:
            return MinerUResult(markdown="# Plain\n")

    monkeypatch.setattr(service, "MinerUClient", FakeMinerU)
    source = tmp_path / "plain.pdf"
    source.write_bytes(b"%PDF")

    prepared = await service.prepare_document(str(source), _settings(tmp_path))

    assert open(prepared.path, encoding="utf-8").read() == "# Plain\n"
    assert not os.path.exists(assets_dir_for(prepared.path))


def test_write_assets_replaces_existing_sidecar_directory(tmp_path):
    cache = str(tmp_path / "doc.pdf.parsed.mineru-v1-standard-auto.md")
    target = write_assets(cache, {"images/old.jpg": PNG, "headings.json": b"[]"})
    assert target == assets_dir_for(cache)

    replaced = write_assets(cache, {"images/new.jpg": PNG, "middle.json": b"{}"})

    assert replaced == target
    assert sorted(os.listdir(os.path.join(target, "images"))) == ["new.jpg"]
    assert sorted(os.listdir(target)) == ["images", "middle.json"]
    assert not [name for name in os.listdir(tmp_path) if ".old-" in name]


def test_write_assets_without_files_removes_existing_sidecar_directory(tmp_path):
    cache = str(tmp_path / "doc.pdf.parsed.sig.md")
    target = write_assets(cache, {"images/a.jpg": PNG})
    assert os.path.isdir(target)

    assert write_assets(cache, {}) is None

    assert not os.path.exists(target)
    assert not [name for name in os.listdir(tmp_path) if ".old-" in name]


def test_write_assets_replaces_directory_holding_read_only_files(tmp_path):
    cache = str(tmp_path / "scan.pdf.parsed.sig.md")
    target = write_assets(cache, {"images/locked.jpg": PNG})
    os.chmod(os.path.join(target, "images", "locked.jpg"), 0o444)

    write_assets(cache, {"images/fresh.jpg": PNG})

    assert sorted(os.listdir(os.path.join(target, "images"))) == ["fresh.jpg"]


def test_write_assets_keeps_previous_sidecars_when_staging_fails(tmp_path, monkeypatch):
    cache = str(tmp_path / "doc.pdf.parsed.sig.md")
    target = write_assets(cache, {"images/keep.jpg": PNG})

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)

    with pytest.raises(OSError):
        write_assets(cache, {"images/next.jpg": PNG})

    assert sorted(os.listdir(os.path.join(target, "images"))) == ["keep.jpg"]
    assert not [name for name in os.listdir(tmp_path) if ".staging-" in name]
