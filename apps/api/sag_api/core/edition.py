"""Bind one local API process to its edition before importing the database engine."""

from __future__ import annotations

import json
import os
import re
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote

from filelock import FileLock
from sqlalchemy.engine import make_url

from sag_api.core.errors import ValidationError
from sag_api.core.paths import absolute_path, resolved_path

if TYPE_CHECKING:
    from sag_api.core.config import Settings


def in_edition(path: str | Path) -> bool:
    target = resolved_path(path)
    return any((parent / ".edition").exists() for parent in (target, *target.parents))


def check_engine_override(settings: Settings, directory: str | Path) -> None:
    """Source configuration may be supplied by clients or loaded from an old database."""
    if not isinstance(directory, (str, Path)):
        raise ValidationError("信源的 engine.data_dir 必须是路径。")
    if settings.edition_id is None:
        if in_edition(directory):
            raise ValidationError("该引擎目录属于独立版本。")
    elif Path(directory) != Path(settings.effective_data_dir):
        raise ValidationError("独立版本的信源只能使用本版引擎目录。")


def _check_unbound(settings: Settings) -> None:
    """Existing installations keep their paths, but cannot open an edition's files."""
    paths = [settings.data_dir, settings.upload_dir]
    if settings.database_url.startswith("sqlite"):
        url = make_url(settings.database_url)
        if url.database and url.database != ":memory:":
            database = url.database
            if database.startswith("file:") and url.query.get("uri") == "true":
                database = unquote(database[5:])
            paths.append(database)
    if settings.dsh_connection_file:
        paths.append(settings.dsh_connection_file)
    if any(in_edition(path) for path in paths):
        raise RuntimeError("该目录属于独立版本，请使用对应版本启动。")


def _check_local(path: Path) -> None:
    # Resolving also catches directory junctions on Windows.
    if resolved_path(path) != path or (path.is_file() and path.stat().st_nlink > 1):
        raise RuntimeError(f"版本目录不能使用重定向或共享文件：{path.name}")


def _check_engine(directory: Path) -> None:
    for path in (directory, directory / "lancedb", directory / "vector-generations", *directory.glob("sag.db*")):
        _check_local(path)


def _check_paths(settings: Settings, root: Path) -> None:
    if (
        settings.database_url != "sqlite+aiosqlite:///./sag.db"
        or absolute_path(settings.data_dir) != root / "engine"
        or absolute_path(settings.upload_dir) != root / "uploads"
        or not settings.dsh_connection_file
        or absolute_path(settings.dsh_connection_file) != root / "connection.json"
        or settings.sag_vector_provider != "lancedb"
        or settings.sag_relational_provider not in (None, "sqlite")
        or settings.dsh_local_discovery
    ):
        raise RuntimeError("独立版本的数据库、存储或连接配置不一致，已停止启动。")

    for name in (
        ".edition",
        ".instance.lock",
        ".secret",
        ".env",
        "connection.json",
        "logs",
        "dsh",
        "aimkb",
        ".storage-upgrades",
        ".storage-upgrades/active-engine.json",
        ".storage-upgrades/backups",
        ".storage-upgrades/staging",
        "uploads",
    ):
        _check_local(root / name)
    for db_file in root.glob("sag.db*"):
        _check_local(db_file)
    _check_engine(root / "engine")


def bind_edition(settings: Settings, profile: str | None) -> str | None:
    """The launcher selects an empty or previously bound directory as the working directory."""
    if profile is None:
        _check_unbound(settings)
        return None

    path = Path(profile)
    if not path.is_absolute() or path.name != "profile.json":
        raise RuntimeError("缺少有效的版本配置文件。")
    data = json.loads(path.read_text(encoding="utf-8"))
    edition = path.parent.name
    root = Path.cwd()
    if (
        not isinstance(data, dict)
        or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", edition)
        or data.get("id") != edition
        or os.environ.get("AIM_EDITION_ID", edition) != edition
        or data.get("features") != []
        or root.name != edition
        or root.resolve() != root
        or in_edition(root.parent)
    ):
        raise RuntimeError("版本标识、功能或工作目录不匹配。")
    _check_paths(settings, root)
    marker = root / ".edition"
    if not marker.exists():
        if any(root.iterdir()):
            raise RuntimeError("目录已有数据且没有版本标识，请先确认归属，不能自动接管。")
        with marker.open("x", encoding="utf-8") as stream:
            stream.write(edition + "\n")
    if marker.read_text(encoding="utf-8").strip() != edition:
        raise RuntimeError("知识库版本标识不匹配，已停止启动。")
    return edition


@contextmanager
def edition_session(settings: Settings):
    """Hold the instance lock through shutdown, including all background work."""
    if settings.edition_id is None:
        yield
        return

    from sag_api.upgrades.active_engine import ActiveEngineStore

    root = absolute_path(settings.data_dir).parent
    with FileLock(root / ".instance.lock", timeout=0):
        # Validate a restored engine before init_db or the connection export can write.
        pointer = ActiveEngineStore(root / ".storage-upgrades" / "active-engine.json")
        active = pointer.resolve(root / "engine")
        if active != root / "engine":
            _check_engine(active)
        key = root / ".secret"
        if not key.exists():
            fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(secrets.token_urlsafe(48))
        settings.secret_key = key.read_text(encoding="utf-8").strip()
        if len(settings.secret_key) < 32:
            raise RuntimeError("版本运行密钥无效。")
        yield
