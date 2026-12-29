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
            "status": "ok", "edition": root.name, "features": [],
            "instanceId": connection["instanceId"],
        }
        wrong = await client.post("auth/login", headers={"X-AIM-Edition": other.name}, json={"name": "Wrong user"})
        assert wrong.status_code == 409
        client.headers["X-AIM-Edition"] = root.name
        token = (await client.post("auth/login", json={"name": "Same user"})).json()["access_token"]
        client.headers["authorization"] = "Bearer " + token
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
                "HF_HUB_OFFLINE": "1", "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            },
        )
        assert (root / "sag.db").is_file() and (root / "engine/sag.db").is_file()
    assert (tmp_path / "a/.secret").read_bytes() != (tmp_path / "b/.secret").read_bytes()
