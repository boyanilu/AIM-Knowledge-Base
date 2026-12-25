"""Run explicitly after building integrations/aimkb-cli. Uses the offline pytest database."""

import asyncio
import base64
import json
import mimetypes
import os
import socket
import subprocess
from pathlib import Path
from uuid import uuid4

import uvicorn

from sag_api.core.config import settings
from sag_api.core.db import SessionLocal, engine
from sag_api.db.models import Document
from sag_api.enums import DocumentStatus
from sag_api.main import create_app
from sag_api.parsing.mineru_artifacts import source_asset_url

CLI = Path(__file__).resolve().parents[3] / "integrations" / "aimkb-cli"

# conftest always isolates the descriptor, but allows storage overrides. Check
# at collection time, before any fixture can touch an existing database.
_root = Path(os.environ["SAG_DSH_CONNECTION_FILE"]).parent
if (
    engine.dialect.name != "sqlite"
    or Path(engine.url.database or "") != _root / "sag.db"
    or any(Path(path).parent != _root for path in (settings.data_dir, settings.upload_dir))
):
    raise RuntimeError("Unset SAG_DATABASE_URL, SAG_DATA_DIR and SAG_UPLOAD_DIR for this offline test")


async def test_personal_cli_contract(tmp_path, monkeypatch):
    # The CLI must discover this server and sign in independently of the connector.
    descriptor = tmp_path / "connection.json"
    monkeypatch.setattr(settings, "auth_mode", "local")
    monkeypatch.setattr(settings, "dsh_connection_file", str(descriptor))
    monkeypatch.setattr(settings, "search_source_candidate_limit", 1)
    env = {
        **{k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ},
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
        "SAG_CLI_CONFIG": str(tmp_path / "config.yaml"),
        "SAG_DSH_CONNECTION_FILE": str(descriptor),
    }
    keyring = (CLI / "tests/support/file-keyring.mjs").as_uri()

    async def run(*args, code=0):
        result = await asyncio.to_thread(
            subprocess.run,
            ["node", "--import", keyring, CLI / "dist/cli.js", "--json", *args],
            env=env, cwd=tmp_path, capture_output=True, timeout=20,
        )
        assert result.stdout, f"CLI exited {result.returncode} without a JSON response"
        response = json.loads(result.stdout)
        assert result.returncode == code, response.get("error", {}).get("code")
        assert response["schema"] == "aimkb.cli.v1" and response["ok"] == (code == 0)
        return response["error" if code else "data"]

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        monkeypatch.setattr(settings, "dsh_public_url", origin)
        app = create_app()
        async with app.router.lifespan_context(app):
            server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        if task.done():
                            await task
                            raise RuntimeError("API stopped before startup")
                        await asyncio.sleep(0.01)

                assert (await run("auth", "login", "--name", "CLI test"))["authenticated"]
                created = await run("source", "create", "CLI smoke")
                assert created["verified"] and created["outcome"] == "confirmed"
                source = created["sourceId"]
                receipt = await run("operation", "get", created["operationKey"])
                assert receipt["sourceId"] == source
                # No published documents or model calls are needed to verify search scope.
                search = ("search", "sample", "--source", source)
                assert (await run(*search))["sections"] == []
                error = await run(*search, "another", code=2)
                assert (error["code"], error["problemCode"]) == ("INVALID_ARGUMENT", "too_many_search_sources")

                # Publication survives a failed image stage. Exercise the real
                # DocumentOut response without invoking a parser or model.
                document_id = uuid4().hex
                raw = Path(settings.upload_dir) / source / f"{document_id}_sample.md"
                async with SessionLocal() as session:
                    doc = Document(
                        id=document_id, source_id=source, filename="sample.md", storage_path=str(raw),
                        status=DocumentStatus.FAILED, processing_stage="image_indexing", sag_source_id="published",
                    )
                    session.add(doc)
                    await session.commit()
                result = await run("document", "status", document_id, "--source", source)
                assert result["searchable"] and result["document"]["status"] == "failed"
                summary = await run("source", "status", source)
                assert summary["documents"]["searchable"] and summary["documents"]["failed"] == 1

                # Windows may have no registered WebP type. The CLI verifies both the header and the bytes.
                parsed = raw.with_name(raw.name + ".parsed.v1.md")
                assets = parsed.with_suffix(".assets")
                image = assets / "images" / "sample.webp"
                image.parent.mkdir(parents=True)
                image.write_bytes(base64.b64decode("UklGRh4AAABXRUJQVlA4TBEAAAAvAkAAAAfQq050s/+BiOh/AAA="))
                parsed.write_text(f"![sample]({assets.name}/images/{image.name})", encoding="utf-8")
                monkeypatch.delitem(mimetypes.types_map, ".webp", raising=False)
                url = source_asset_url(source, "published", assets.name, image.name)
                dest = tmp_path / image.name
                result = await run("read-image", "--url", url, "--dest", dest)
                assert result["media_type"] == "image/webp" and dest.read_bytes() == image.read_bytes()
            finally:
                server.should_exit = True
                await task
