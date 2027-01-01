"""Storage ownership and a process-level restart test with two disposable libraries."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from filelock import Timeout

from sag_api.core.config import Settings
from sag_api.core.edition import bind_edition, edition_session
from sag_api.core.errors import ValidationError

API = Path(__file__).resolve().parents[1]
PROFILES = API.parents[1] / "editions"


@pytest.fixture
def edition(tmp_path, monkeypatch):
    root = tmp_path / "a"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("AIM_EDITION_ID", "a")
    settings = Settings(
        _env_file=None, database_url="sqlite+aiosqlite:///./sag.db", data_dir=str(root / "engine"),
        upload_dir=str(root / "uploads"), dsh_connection_file=str(root / "connection.json"),
    )
    return settings, str(PROFILES / "a/profile.json")


def test_existing_library_cannot_be_adopted_or_relabeled(edition):
    settings, profile = edition
    db = Path("sag.db")
    db.write_bytes(b"existing library")
    assert bind_edition(settings, None) is None
    with pytest.raises(RuntimeError, match="没有版本标识"):
        bind_edition(settings, profile)
    marker = Path(".edition")
    assert not marker.exists()
    for owner in ("b", "", "a\nb"):
        marker.write_text(owner, encoding="utf-8")
        with pytest.raises(RuntimeError, match="标识不匹配"):
            bind_edition(settings, profile)
        with pytest.raises(RuntimeError, match="属于独立版本"):
            bind_edition(settings, None)
        assert marker.read_text(encoding="utf-8") == owner
    assert db.read_bytes() == b"existing library"


def test_mixed_storage_fails_before_first_write(edition, tmp_path):
    settings, profile = edition
    for field, value in {
        "database_url": "sqlite+aiosqlite:///../b/sag.db", "data_dir": "../b/engine",
        "upload_dir": "../b/uploads", "dsh_connection_file": "../b/connection.json",
        "sag_relational_provider": "postgres", "sag_vector_provider": "es", "dsh_local_discovery": True,
    }.items():
        with pytest.raises(RuntimeError, match="配置不一致"):
            bind_edition(settings.model_copy(update={field: value}), profile)
    with pytest.raises(RuntimeError, match="不匹配"):
        bind_edition(settings, str(PROFILES / "b/profile.json"))
    assert not list(Path.cwd().iterdir()) and not (tmp_path / "b").exists()


def test_lock_key_and_restored_engine_remain_local(edition, tmp_path):
    from sag_api.desktop import _initialize_windows_profile
    from sag_api.upgrades.types import StorageUpgradeError

    settings, profile = edition
    settings._edition = bind_edition(settings, profile)
    _initialize_windows_profile(Path.cwd())
    assert not Path(".env").exists()
    with edition_session(settings):
        secret = settings.secret_key
        with pytest.raises(Timeout), edition_session(settings):
            pytest.fail("admitted a second writer")
    with edition_session(settings):
        assert settings.secret_key == secret
    pointer = Path(".storage-upgrades/active-engine.json")
    pointer.parent.mkdir()
    pointer.write_text(json.dumps({
        "schema_version": 1, "configured_engine": settings.data_dir, "active_engine": str(tmp_path / "b/engine"),
    }))
    with pytest.raises(StorageUpgradeError), edition_session(settings):
        pytest.fail("accepted a foreign active engine")
    assert not (tmp_path / "b").exists()


def test_source_overrides_cannot_reopen_marked_storage(edition, tmp_path):
    from sag_api.sag.config_builder import build_engine_config

    settings, profile = edition
    settings._edition = bind_edition(settings, profile)
    other = tmp_path / "b"
    other.mkdir()
    (other / ".edition").write_text("b")
    overrides = {"data_dir": str(other / "engine")}
    for target in (settings, Settings(_env_file=None)):
        with pytest.raises(ValidationError):
            build_engine_config(target, overrides=overrides)
    shared = other / "sag.db"
    shared.write_bytes(b"foreign database")
    Path("sag.db").hardlink_to(shared)
    with pytest.raises(RuntimeError, match="共享文件"):
        bind_edition(settings, profile)
    assert shared.read_bytes() == b"foreign database"


def test_server_edition_is_opt_in_and_cannot_adopt_local_files(edition):
    settings, profile = edition
    server = settings.model_copy(update={
        "edition_server_storage": True,
        "database_url": "dm+dmAsync://app@db/APP",
        "sag_relational_provider": "dm",
    })
    with pytest.raises(RuntimeError, match="版本配置文件"):
        bind_edition(server, None)
    with pytest.raises(RuntimeError, match="配置不一致"):
        bind_edition(server.model_copy(update={"sag_relational_provider": "opengauss"}), profile)
    bind_edition(settings, profile)
    local = Path("engine")
    local.mkdir()
    with pytest.raises(RuntimeError, match="旧目录"):
        bind_edition(server, profile)
    assert not Path(".server-storage").exists()
    local.rmdir()
    Path(".env").write_text("# private settings")
    bind_edition(server, profile)
    marker = Path(".server-storage")
    identity = marker.read_text()
    bind_edition(server, profile)
    assert marker.read_text() == identity
    with pytest.raises(RuntimeError, match="配置不一致"):
        bind_edition(settings, profile)
    marker.write_text("x")
    with pytest.raises(RuntimeError, match="标记无效"):
        bind_edition(server, profile)


@pytest.mark.parametrize(("provider", "other"), [("lancedb", "oceanbase"), ("oceanbase", "lancedb")])
def test_oceanbase_edition_keeps_its_vector_store_on_restart(edition, provider, other):
    from sag_api.sag.config_builder import build_engine_config

    settings, profile = edition
    server = settings.model_copy(update={
        "edition_server_storage": True,
        "database_url": "oceanbase+aiomysql://app@db/meta",
        "sag_relational_provider": "oceanbase",
        "sag_oceanbase_host": "db",
        "sag_oceanbase_user": "app",
        "sag_oceanbase_database": "knowledge",
        "sag_vector_provider": provider,
    })
    marker = Path(".server-storage")
    if provider == "oceanbase":
        # Native-vector editions created by 0.0.12 have an unprefixed 32-digit ID.
        Path(".edition").write_text("a\n")
        marker.write_text("a" * 32 + "\n")
    server._edition = bind_edition(server, profile)
    original = marker.read_bytes()
    assert len(original.strip()) <= 32
    config = build_engine_config(server)
    assert config.relational.provider == "oceanbase" and config.relational.database == "knowledge"
    assert config.vector.provider == provider
    if provider == "lancedb":
        assert Path(config.vector.path) == Path.cwd() / "engine" / "lancedb"
    else:
        assert config.vector.connection.database == "knowledge"
    with pytest.raises(RuntimeError, match="标记"):
        bind_edition(server.model_copy(update={"sag_vector_provider": other}), profile)
    bind_edition(server, profile)
    assert marker.read_bytes() == original


def test_server_edition_rejects_unsupported_vector_store_before_claim(edition):
    settings, profile = edition
    for url, provider, vector in (
        ("oceanbase+aiomysql://app@db/meta", "oceanbase", "pgvector"),
        ("opengauss+async_gaussdb://app@db/meta", "opengauss", "oceanbase"),
    ):
        candidate = settings.model_copy(update={
            "edition_server_storage": True, "database_url": url,
            "sag_relational_provider": provider, "sag_vector_provider": vector,
        })
        with pytest.raises(RuntimeError, match="配置不一致"):
            bind_edition(candidate, profile)
    assert not Path(".server-storage").exists()


def test_server_ownership_is_checked_before_claim_and_on_each_reopen():
    from sqlalchemy import create_engine, inspect

    from sag_api.sag.edition_storage import _check_database

    with create_engine("sqlite://").begin() as conn:
        _check_database(conn, "first", "a", "metadata", False)
        assert not inspect(conn).get_table_names()
        _check_database(conn, "first", "a", "metadata", True)
        _check_database(conn, "first", "a", "metadata", False)
        for installation, name, purpose in (
            ("second", "a", "metadata"), ("first", "b", "metadata"),
            ("first", "a", "knowledge"), (None, None, "metadata"),
        ):
            with pytest.raises(RuntimeError):
                _check_database(conn, installation, name, purpose, True)
        _check_database(conn, "first", "a", "metadata", False)

    with create_engine("sqlite://").begin() as conn:
        conn.exec_driver_sql("CREATE TABLE personal (id INTEGER)")
        with pytest.raises(RuntimeError, match="不能自动接管"):
            _check_database(conn, "first", "a", "metadata", True)
        assert inspect(conn).get_table_names() == ["personal"]


@pytest.mark.asyncio
async def test_refused_server_claim_closes_the_pool_before_startup(monkeypatch):
    from unittest.mock import AsyncMock

    from sag_api import main
    from sag_api.sag import edition_storage

    dispose, migrate = AsyncMock(), AsyncMock()
    monkeypatch.setattr(main, "dispose_db", dispose)
    monkeypatch.setattr(main, "init_db", migrate)
    monkeypatch.setattr(main.settings, "sag_relational_provider", "dm")
    monkeypatch.setattr(main, "require_storage_drivers", lambda *_: None)
    monkeypatch.setattr(edition_storage, "check_server_storage", AsyncMock(side_effect=RuntimeError("ownership")))
    app = main.create_app()
    with pytest.raises(RuntimeError, match="ownership"):
        async with app.router.lifespan_context(app):
            pytest.fail("opened a foreign edition")
    migrate.assert_not_awaited()
    dispose.assert_awaited_once_with()


async def _check_pcd(client, root: Path, source_id: str):
    """Check both the public surface and the physical tables of the running edition."""
    from sqlalchemy import inspect

    from sag_api.core.config import settings
    from sag_api.core.db import engine
    from sag_api.main import app
    from sag_api.tools import registry
    from tests.test_ask_stream import ToolSchemaLLM

    enabled = root.name == "b"
    prefix = "manufacturing/pcd"
    tool = "search_pcd_conditions"
    assert registry.has(tool) is enabled
    assert ("sag_api.db.models.pcd" in sys.modules) is enabled
    async with engine.connect() as connection:
        tables = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
    assert {t for t in tables if t.startswith("pcd_")} == (
        {"pcd_indexes", "pcd_conditions", "pcd_references", "pcd_index_progress"} if enabled else set()
    )
    paths = {p for p in app.openapi()["paths"] if p.startswith(f"/api/v1/{prefix}/")}
    expected = {
        "index", "search", "{source_id}/{index_id}/page", "{source_id}/{index_id}/rows/{row_no}/preview",
        "{source_id}/{index_id}/rows/{row_no}/document/{view}",
    } if enabled else set()
    assert paths == {f"/api/v1/{prefix}/{suffix}" for suffix in expected}
    connection = json.loads((root / "connection.json").read_text(encoding="utf-8"))
    headers = {"authorization": "Bearer " + connection["accessToken"]}
    for auth in ({}, headers):
        search = await client.post(f"{prefix}/search", headers=auth, json={"source_ids": [source_id]})
        assert search.status_code == (200 if enabled else 404)
        if enabled:
            assert search.json()["row_count"] == 0
    index = await client.post(f"{prefix}/index", json={"source_id": source_id}, headers=headers)
    page = await client.get(f"{prefix}/{source_id}/missing/page", headers=headers)
    assert index.status_code == page.status_code == (401 if enabled else 404)
    row = f"{prefix}/{source_id}/missing/rows/1"
    for view in ("pdf", "markdown"):
        document = await client.get(f"{row}/document/{view}", headers=headers)
        assert document.status_code == (401 if enabled else 404)
    preview = f"{row}/preview"
    assert (await client.get(preview, headers=headers)).status_code == 404
    denied = await client.get(preview, headers={"authorization": "Bearer invalid"})
    assert denied.status_code == (401 if enabled else 404)
    if enabled:
        assert (await client.post(f"{prefix}/search", headers=headers, json={})).status_code == 422
        assert (await client.post(f"{prefix}/search", json={})).status_code == 200
        assert (await client.patch(f"sources/{source_id}", json={"hidden": True})).is_success
        scope = {"source_ids": [source_id]}
        assert (await client.post(f"{prefix}/search", headers=headers, json=scope)).status_code == 404
        assert (await client.post(f"{prefix}/search", json=scope)).status_code == 200
        assert (await client.patch(f"sources/{source_id}", json={"hidden": False})).is_success

    # A single keyword forces local exact lookup only on B, even without a code.
    app.state.llm = llm = ToolSchemaLLM()
    agent = (await client.get("agents/default")).json()
    assert agent["name"] == settings.edition.web
    for query, exact in (
        ("根据知识库解释如何避免 2024-T3 材料腐蚀", False),
        ("查设备 R-020-L01", enabled),
        ("有哪些工况？", enabled),
    ):
        base = f"agents/{agent['id']}/threads"
        thread = (await client.post(base, json={})).json()
        reply = await client.post(f"{base}/{thread['id']}/ask", json={"query": query, "web_enabled": True})
        assert reply.status_code == 200
        request = llm.requests[-1]
        names = [entry["function"]["name"] for entry in request.tools]
        system = next(m.content for m in request.messages if m.role == "system")
        assert agent["name"] in system
        assert (tool in system) is exact
        if exact:
            assert names == [tool]
            assert request.tool_choice == {"type": "function", "function": {"name": tool}}
            assert request.metadata["web_enabled"] is False
            assert "未完成 PCD 精确检索" in reply.text
        else:
            assert tool not in names and "search_context" in names
            assert request.metadata["web_enabled"] is True

    if enabled:
        from sag_agent import ModelChunk, ToolCall

        class SpeculativeLLM(ToolSchemaLLM):
            async def stream_turn(self, request, cancellation):
                if not self.requests:
                    self.requests.append(request)
                    call = ToolCall(id="pcd1", name=tool, arguments={"device": "R-020-L01"})
                    yield ModelChunk(tool_calls=(call,), finish_reason="tool_calls")
                    return
                yield ModelChunk(text_delta="请尝试第零行", finish_reason="stop")

        app.state.llm = SpeculativeLLM()
        thread = (await client.post(base, json={})).json()
        route = f"{base}/{thread['id']}"
        reply = await client.post(f"{route}/ask", json={"query": "查设备 R-020-L01", "source_ids": [source_id]})
        assert reply.status_code == 200 and "请尝试第零行" not in reply.text
        messages = (await client.get(f"{route}/messages")).json()["items"]
        saved = next(row["content"] for row in messages if row["role"] == "assistant")
        assert "没有已建索引的 PCD 文件" in saved and saved in reply.text


async def _check_common_retrieval(client):
    """Customer builds do not advertise or accept scoring options, even as disabled choices."""
    from sag_api.main import app

    assert "jev" not in json.dumps(app.openapi()).lower()
    for path in ("system/model-config", "system/capabilities"):
        response = await client.get(path)
        assert response.status_code == 200
        assert "jev" not in response.text.lower()
        assert response.json()["search_strategy"] == "multi_es_fast"
    assert (await client.post("system/model-config/jev/test", json={})).status_code == 404
    for patch in ({"jev_model": "sample"}, {"search_strategy": "multi_jev"}):
        response = await client.put("system/model-config", json=patch)
        assert response.status_code == 422 and "jev" not in response.text.lower()
    for path, body in (("search", {"strategy": "multi_jev"}),
                       ("search/eval-compare", {"strategies": ["vector", "multi_jev"]})):
        assert (await client.post(path, json={"query": "test", **body})).status_code == 422
    saved = await client.put("system/model-config", json={"search_top_k": 9})
    assert saved.status_code == 200 and "jev" not in saved.text.lower()
    assert saved.json()["config"]["search_top_k"] == 9


async def _exercise_api():
    """Runs in an isolated interpreter so settings, engines and startup are real."""
    import httpx

    from sag_api.main import app

    root = Path.cwd()
    other = root.parent / ("b" if root.name == "a" else "a")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local/api/v1/",
    ) as client:
        health = (await client.get("system/health")).json()
        connection = json.loads((root / "connection.json").read_text(encoding="utf-8"))
        assert len(connection["instanceId"]) == 32
        assert health == {
            "status": "ok", "edition": root.name, "features": ["pcd"] if root.name == "b" else [],
            "instanceId": connection["instanceId"],
        }
        wrong = await client.post("auth/login", headers={"X-AIM-Edition": other.name}, json={"name": "Wrong user"})
        assert wrong.status_code == 409
        client.headers["X-AIM-Edition"] = root.name
        token = (await client.post("auth/login", json={"name": "Same user"})).json()["access_token"]
        client.headers["authorization"] = "Bearer " + token
        await _check_common_retrieval(client)
        record = root / "source-id"
        if not record.exists():
            assert (await client.get("sources")).json() == []
            body = {"name": "Same source", "description": root.name}
            invalid = {**body, "config": {"engine": {"data_dir": str(other / "engine")}}}
            assert (await client.post("sources", json=invalid)).status_code == 422
            created = await client.post("sources", json=body)
            assert created.status_code == 201
            record.write_text(created.json()["id"])
        sources = (await client.get("sources")).json()
        assert [(s["id"], s["description"]) for s in sources] == [(record.read_text(), root.name)]
        assert (await client.get("sources/" + record.read_text())).status_code == 200
        await _check_pcd(client, root, record.read_text())
        if (other / "source-id").exists():
            assert (await client.get("sources/" + (other / "source-id").read_text())).status_code == 404
            foreign = json.loads((other / "connection.json").read_text(encoding="utf-8"))
            headers = {"authorization": "Bearer " + foreign["accessToken"]}
            assert (await client.get("sources", headers=headers)).status_code == 401


def test_two_editions_survive_restart_in_separate_processes(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("SAG_", "AIM_", "KG_", "DSH_"))}
    script = (
        f"import sys, asyncio; sys.path.insert(0, {str(API)!r}); "
        "from tests.test_edition_storage import _exercise_api; asyncio.run(_exercise_api())"
    )
    for name in ("a", "b", "a", "b"):
        root = tmp_path / name
        root.mkdir(exist_ok=True)
        subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", script], cwd=root, check=True, timeout=120,
            env={
                **env, "AIM_EDITION_ID": name, "SAG_EDITION_FILE": str(PROFILES / name / "profile.json"),
                "SAG_DATABASE_URL": "sqlite+aiosqlite:///./sag.db", "SAG_DATA_DIR": str(root / "engine"),
                "SAG_UPLOAD_DIR": str(root / "uploads"), "SAG_DSH_CONNECTION_FILE": str(root / "connection.json"),
                "SAG_DEBUG": "false", "SAG_ENGINE_WARMUP_COUNT": "0", "PYTHON_DOTENV_DISABLED": "1",
                "SAG_SEARCH_STRATEGY": "multi_jev", "SAG_JEV_ENDPOINT": "https://example.test/score",
                "HF_HUB_OFFLINE": "1", "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            },
        )
        assert (root / "sag.db").is_file() and (root / "engine/sag.db").is_file()
    assert (tmp_path / "a/.secret").read_bytes() != (tmp_path / "b/.secret").read_bytes()
