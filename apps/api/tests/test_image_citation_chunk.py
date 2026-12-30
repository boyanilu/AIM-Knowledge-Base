"""The image deep link must display an actual reference to a still-readable publication."""

from aimlab.sag.db.models import ArticleSection, SourceChunk
from fastapi import Request
from httpx import ASGITransport, AsyncClient

from sag_api.core.config import settings
from sag_api.core.db import SessionLocal
from sag_api.core.deps import get_current_user_or_connector
from sag_api.core.paths import storage_id
from sag_api.db.models import Document
from sag_api.main import create_app
from sag_api.services import citation_preview
from tests.test_document_published_content import publication_body as publication_body


async def test_chunk_image_navigation_preserves_text_and_checks_the_complete_resource(
    publication_body, tmp_path, monkeypatch,
):
    manager, source, doc = publication_body
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    raw = tmp_path / storage_id(source.id) / f"{doc.id}_book%20A.pdf"
    raw.parent.mkdir()
    raw.write_bytes(b"%PDF")
    parsed = raw.with_name(raw.name + ".parsed.v1.md")
    assets = parsed.with_suffix(".assets")
    image = assets / "images" / "p1" / "a+1 b.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"IMAGE")
    duplicate = assets / "images" / "p2" / image.name
    duplicate.parent.mkdir()
    duplicate.write_bytes(b"OTHER")
    # Old Markdown used a decoded directory name. Only the committed sidecar can authorize it.
    relative = f"{assets.name}/images/p1/a%2B1%20b.jpg"
    marker = f"![示例]({relative})"
    table = f'<table><tr><td><img src="{relative}" alt="表内图"></td></tr></table>'
    parsed.write_text(marker, encoding="utf-8")
    async with SessionLocal() as session:
        document = await session.get(Document, doc.id)
        document.storage_path = str(raw)
        await session.commit()

    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as store:
        store.add(ArticleSection(
            id="row", article_id=doc.sag_source_id, heading="章节", rank=2, content="行", raw_content="行",
            extra_data={"section_metadata": {"role": "table_row", "start_index": 12, "end_index": 13}},
        ))
        for rank, (key, clean, original) in enumerate((
            ("clean", f"正文\n{marker}", "无关原始内容"),
            ("raw", "清洗正文", f"无关原始内容\n{marker}\n图 2-1 图片标题"),
            ("table", "表格正文", f"无关原始内容\n{table}"),
            ("html", table, ""),
            ("prose", f"只提及 {relative}", f"<!-- {marker} -->"),
        )):
            store.add(SourceChunk(
                id=key, data_source_id=source.sag_source_config_id, source_type="ARTICLE",
                source_id=doc.sag_source_id, content=clean, raw_content=original, rank=rank,
                references=["row"] if key == "table" else [], extra_data={"header_repeated": key == "table"},
            ))
        await store.commit()

    async def authenticate(request: Request):
        request.state.auth_kind = "connector" if request.headers.get("x-test-connector") else "user"

    app = create_app()
    app.state.engine_manager = manager
    app.dependency_overrides[get_current_user_or_connector] = authenticate
    base = f"/api/v1/sources/{source.id}"
    url = f"{base}/assets/{assets.name.replace('%', '%25')}/images/p1/a%2B1%20b.jpg?publication={doc.sag_source_id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def read(key, target=url, **kwargs):
            return await client.get(f"{base}/chunks/{key}", params={"image_url": target}, **kwargs)

        ordinary = (await client.get(f"{base}/chunks/raw")).json()
        assert ordinary["content"] == "清洗正文"
        assert "image_url" not in ordinary
        assert (await read("clean")).json()["content"] == f"正文\n![示例]({url})"
        legacy_url = url.replace("%2520", "%20")
        assert (await read("clean", legacy_url)).json()["content"] == f"正文\n![示例]({legacy_url})"
        preview = (await read("raw")).json()
        assert preview == {**ordinary, "content": f"![示例]({url})\n\n图 2-1 图片标题\n\n清洗正文", "image_url": url}
        assert (await client.get(url)).content == b"IMAGE"
        for key in ("table", "html"):
            payload = (await read(key, headers={"x-test-connector": "yes"})).json()
            assert payload["citation"]["document_id"] == doc.id
            assert f"![表内图]({url})" in payload["content"] and "无关原始内容" not in str(payload)
            assert not {"raw_content", "original_raw_content", "publication_id", "source_span"} & payload.keys()

        assert (await read("prose")).status_code == 404
        for target in (
            url.replace(source.id, "other"), url.replace(doc.sag_source_id, "old"),
            url.replace("/p1/", "/p2/"), url.replace(".assets/", "-other.assets/"),
            url.split("?")[0], url + "&publication=other", url + "#source", "https://remote.invalid" + url,
        ):
            assert (await read("raw", target)).status_code == 404, target
        image.write_bytes(b"")
        assert (await read("raw")).status_code == 404
        image.unlink()
        assert (await read("raw")).status_code == 404
        assert (await client.get(f"{base}/chunks/raw")).json() == ordinary

        image.write_bytes(b"IMAGE")
        resolve = citation_preview.published_image_assets

        async def switch_publication(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            async with SessionLocal() as writer:
                document = await writer.get(Document, doc.id)
                document.sag_source_id = "new"
                await writer.commit()
            return result

        monkeypatch.setattr(citation_preview, "published_image_assets", switch_publication)
        assert (await read("raw")).status_code == 404
