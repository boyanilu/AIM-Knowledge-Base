"""A failed published image job offers both a cheap retry and a confirmed fresh parse."""

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from sag_api.api.v1 import documents as routes
from sag_api.core.config import settings
from sag_api.core.errors import ApiError
from sag_api.db.models import Document, Job, Source
from sag_api.enums import DocumentStatus, JobStatus
from sag_api.parsing.mineru_artifacts import assets_dir_for
from sag_api.parsing.service import PreparedDocument
from sag_api.services import document_service
from sag_api.services.document_image_artifacts import published_asset_image
from tests import test_document_image_processing as images
from tests.document_requests import controller_processing_identity

workspace = images.workspace


def test_markdown_reparse_keeps_its_bound_image_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    raw = tmp_path / "src" / "doc_chapter.md"
    doc = Document(id="doc", source_id="src", filename="chapter.md", storage_path=str(raw))
    image = Path(assets_dir_for(str(raw))) / "images" / "diagram.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"diagram")
    raw.write_text("![Diagram](doc_chapter.assets/images/diagram.png)")

    candidate = Path(document_service._snapshot_document_input(doc, "next")["path"])
    expected = Path(assets_dir_for(str(candidate)))
    assert candidate.parent != raw.parent and candidate.read_bytes() == raw.read_bytes()
    assert expected.name == image.parent.parent.name
    assert (expected / "images" / image.name).read_bytes() == image.read_bytes()


@pytest.fixture
async def failed_images(workspace, monkeypatch):
    ws = workspace
    monkeypatch.setattr(settings, "upload_dir", ws.settings.upload_dir)
    monkeypatch.setattr(routes, "SessionLocal", ws.sessions)
    images._figures(ws, 2)
    (ws.images / "2.png").unlink()
    await images._run(ws)
    doc, job, _ = await images._state(ws)
    assert doc.status == DocumentStatus.FAILED and doc.has_publication
    assert job.status == JobStatus.FAILED and doc.processed_images == 1
    ws.engine.document_processing_identity.side_effect = lambda _, path, **_kw: controller_processing_identity(path)
    app = FastAPI()
    app.include_router(routes.router)
    app.state.engine_manager = ws.engine
    app.state.job_queue = ws.queue

    async def session():
        async with ws.sessions() as db:
            yield db

    @app.exception_handler(ApiError)
    async def api_error(_request, error):
        return JSONResponse(error.to_envelope(), status_code=error.status_code)

    app.dependency_overrides[routes.get_current_user_or_connector] = lambda: None
    app.dependency_overrides[routes.get_session] = session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def post(**body):
            return await client.post(f"/sources/src/documents/{ws.doc_id}/reprocess", json=body)

        yield ws, post


async def _challenge(post):
    response = await post(restart_from_original=True)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "document_restart_required" and error["restart_reason"] == "image_reprocessing_requested"
    return error["confirmation_token"]


async def test_confirmed_parse_preserves_each_publication_until_the_next_one_succeeds(failed_images):
    ws, post = failed_images
    for generation in (2, 3):
        # The second restart uses a previously published candidate as its original input.
        _, old, _ = await images._state(ws)
        token = await _challenge(post)
        assert await _challenge(post) == token
        assert (await post(confirmation_token=token)).status_code == 409
        assert ws.queue._queue.empty()
        first = await post(restart_from_original=True, confirmation_token=token)
        again = await post(restart_from_original=True, confirmation_token=token)
        assert first.status_code == again.status_code == 200
        ws.job_id = first.json()["id"]
        assert again.json()["id"] == ws.job_id != old.id and ws.queue._queue.qsize() == 1
        async with ws.sessions() as session:
            job = await session.get(Job, ws.job_id)
            doc = await session.get(Document, ws.doc_id)
            assert doc.control_revision == generation and doc.status == DocumentStatus.PENDING
            assert doc.has_publication and doc.sag_source_id == old.image_checkpoint["publication_id"]
            assert job.image_checkpoint is None and "process_request" not in job.payload
            raw = Path(job.payload["input_artifact"]["path"])
            assert raw.parent != Path(doc.storage_path).parent and raw.read_bytes() == ws.raw.read_bytes()
            assert [child.name for child in raw.parent.iterdir()] == [raw.name]
            visible = await published_asset_image(
                session, await session.get(Source, "src"), doc.sag_source_id, ws.images.parent.name,
                "1.png", upload_dir=ws.settings.upload_dir, engine_manager=ws.engine,
            )
            assert Path(visible).samefile(ws.images / "1.png")
            if generation == 2:
                # SQLite timestamps can tie within a second and UUID order is random.
                # Put the retired job first deterministically to exercise that ordering.
                previous = await session.get(Job, old.id)
                previous.created_at = job.created_at + timedelta(seconds=1)
                await session.commit()

        parsed = Path(f"{raw}.parsed.v1.md")
        ws.images = parsed.with_suffix(".assets") / "images"
        images._figures(SimpleNamespace(images=ws.images, parsed=parsed), 2)
        if generation == 2:
            (ws.images / "2.png").unlink()
        ws.parse.return_value = PreparedDocument(str(parsed), "mineru")
        await images._run(ws)
        assert ws.parse.await_count == ws.engine.process_document.await_count == generation
        assert ws.parse.await_args.args[0] == str(raw) and ws.parse.await_args.kwargs["state"] is None
        after, replacement, _ = await images._state(ws)
        assert replacement.image_checkpoint["publication_id"] != old.image_checkpoint["publication_id"]
        assert after.status == (DocumentStatus.FAILED if generation == 2 else DocumentStatus.READY)
    assert after.processed_images == after.total_images == 2
    assert (await post(restart_from_original=True)).status_code == 409
    assert (await post(retry_images_only=True)).status_code == 409
    assert (await post(retry_from_checkpoint=True)).status_code == 409
    assert ws.queue._queue.empty()


@pytest.mark.parametrize("retry_body", [{}, {"retry_images_only": True}])
async def test_canceled_reparse_keeps_the_image_only_retry_and_invalidates_its_old_dialog(failed_images, retry_body):
    ws, post = failed_images
    token = await _challenge(post)
    doc, job, _ = await images._state(ws)
    assert doc.status == DocumentStatus.FAILED and doc.processing_stage == "image_indexing"
    assert job.status == JobStatus.FAILED and job.error
    assert (await post(retry_from_checkpoint=True, confirmation_token=token)).status_code == 422
    assert (await post(retry_from_checkpoint=True, restart_from_original=True)).status_code == 422
    assert (await post(retry_images_only=True, confirmation_token=token)).status_code == 422
    assert (await post(retry_images_only=True, restart_from_original=True)).status_code == 422
    ws.raw.unlink()
    assert (await post(**retry_body)).json()["id"] == ws.job_id
    await images._run(ws)
    stale = await post(restart_from_original=True, confirmation_token=token)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "conflict"
    assert ws.queue._queue.empty()
    ws.parse.assert_awaited_once()
    ws.engine.process_document.assert_awaited_once()
    ws.encode.assert_awaited_once()


async def test_fresh_parse_failure_leaves_the_previous_images_available(failed_images):
    ws, post = failed_images
    token = await _challenge(post)
    _, previous, _ = await images._state(ws)
    job = await post(restart_from_original=True, confirmation_token=token)
    ws.job_id = job.json()["id"]
    ws.parse.side_effect = ValueError("parser failed")
    await images._run(ws)
    doc, candidate, source = await images._state(ws)
    assert candidate.status == JobStatus.FAILED and doc.has_publication
    assert candidate.payload["failure_retryable"] is False and "processing_identity" in candidate.payload
    async with ws.sessions() as session:
        visible = await published_asset_image(
            session, source, previous.image_checkpoint["publication_id"], ws.images.parent.name,
            "1.png", upload_dir=ws.settings.upload_dir, engine_manager=ws.engine,
        )
        assert Path(visible).samefile(ws.images / "1.png")

    # A failed pre-publication candidate has its own original, distinct from the live version.
    candidate_input = Path(candidate.payload["input_artifact"]["path"])
    assert candidate_input != ws.raw
    candidate_input.write_bytes(b"replacement input")
    prompt = await post(restart_from_original=True)
    assert prompt.status_code == 409
    error = prompt.json()["error"]
    assert error["restart_reason"] == "document_reprocessing_requested"
    restarted = await post(restart_from_original=True, confirmation_token=error["confirmation_token"])
    assert restarted.status_code == 200
    async with ws.sessions() as session:
        new_job = await session.get(Job, restarted.json()["id"])
        current = await session.get(Document, ws.doc_id)
        assert current.sag_source_id == previous.image_checkpoint["publication_id"]
        assert Path(current.storage_path) == ws.raw
        assert Path(new_job.payload["input_artifact"]["path"]).read_bytes() == candidate_input.read_bytes()


async def test_confirmation_reloads_a_concurrent_job_update_without_overwriting_it(failed_images):
    ws, post = failed_images

    async def update_during_identity(_config, path, **_kwargs):
        if ws.engine.document_processing_identity.await_count == 1:
            async with ws.sessions() as session:
                job = await session.get(Job, ws.job_id)
                job.payload = {**job.payload, "concurrent_update": True}
                await session.commit()
        return controller_processing_identity(path)

    ws.engine.document_processing_identity.side_effect = update_during_identity
    token = await _challenge(post)
    _, job, _ = await images._state(ws)
    assert job.payload["concurrent_update"] and job.payload["restart_confirmation"]["token"] == token
    assert ws.queue._queue.empty()


@pytest.mark.parametrize("change", ["removed", "removed_before_copy", "modified", "publication", "before_claim"])
async def test_reparse_rechecks_the_source_and_current_publication(failed_images, change):
    ws, post = failed_images
    token = await _challenge(post)
    if change == "removed":
        ws.raw.unlink()
    elif change == "removed_before_copy":
        def remove_after_read(_config, path, **_kwargs):
            target = controller_processing_identity(path)
            ws.raw.unlink()
            return target

        ws.engine.document_processing_identity.side_effect = remove_after_read
    elif change == "modified":
        ws.raw.write_bytes(b"new input")
    elif change == "before_claim":
        async def change_during_copy(_config, path, **_kwargs):
            if Path(path) != ws.raw:
                async with ws.sessions() as session:
                    (await session.get(Document, ws.doc_id)).published_operation_id = "a-new-operation"
                    await session.commit()
            return controller_processing_identity(path)

        ws.engine.document_processing_identity.side_effect = change_during_copy
    else:
        async with ws.sessions() as session:
            (await session.get(Document, ws.doc_id)).sag_source_id = "another-publication"
            await session.commit()
    response = await post(restart_from_original=True, confirmation_token=token)
    assert response.status_code == 409 and ws.queue._queue.empty()
    error = response.json()["error"]
    if change == "modified":
        assert error["restart_reason"] == "confirmation_target_changed"
        assert error["confirmation_token"] != token
    elif change.startswith("removed"):
        assert error["restart_reason"] == "resume_input_unavailable" and "confirmation_token" not in error
    else:
        assert error["code"] == "conflict"
