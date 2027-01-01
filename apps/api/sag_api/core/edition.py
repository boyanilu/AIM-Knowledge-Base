"""Bind one local API process to its edition before importing the database engine."""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import unquote

from filelock import FileLock
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy.engine import make_url

from sag_api.core.errors import ValidationError
from sag_api.core.paths import absolute_path, resolved_path, source_location

if TYPE_CHECKING:
    from sag_api.core.config import Settings


# Public correlation only. A stale connection file must not direct a client to
# another library that later reuses the same edition and port.
INSTANCE_ID = secrets.token_hex(16)
_Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class EditionProfile(BaseModel, frozen=True, extra="forbid"):
    """Only public, process-wide product settings belong in a profile."""

    id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")
    web: _Label
    agent: _Label
    slogan: _Label
    features: tuple[Literal["pcd", "jev"], ...]

    @field_validator("features")
    @classmethod
    def unique_features(cls, features):
        if len(set(features)) != len(features):
            raise ValueError("Duplicate edition feature")
        return features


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
    clients = directory / "client-access"
    for path in (
        directory, directory / "octx", directory / "vector-generations", *directory.glob("sag.db*"),
        clients, clients / "authority.key", clients / "authority.lock", *clients.glob("sessions.sqlite*"),
    ):
        _check_local(path)
    for base in (directory / "lancedb", *(directory / "vector-generations").glob("*")):
        _check_local(base)
        for table in base.glob("*.lance"):
            _check_local(table)


def _check_paths(settings: Settings, root: Path) -> None:
    if settings.edition_server_storage:
        provider = settings.metadata_provider
        valid_storage = (
            provider is not None
            and settings.sag_relational_provider == provider
            and (
                settings.sag_vector_provider == "lancedb"
                or (provider == "oceanbase" and settings.sag_vector_provider == "oceanbase")
            )
            and not any(root.glob("sag.db*"))
            and not any((root / "engine").glob("sag.db*"))
        )
    else:
        valid_storage = (
            settings.database_url == "sqlite+aiosqlite:///./sag.db"
            and settings.sag_vector_provider == "lancedb"
            and settings.sag_relational_provider in (None, "sqlite")
            and not (root / ".server-storage").exists()
        )
    if (
        not valid_storage
        or absolute_path(settings.data_dir) != root / "engine"
        or absolute_path(settings.upload_dir) != root / "uploads"
        or not settings.dsh_connection_file
        or absolute_path(settings.dsh_connection_file) != root / "connection.json"
        or settings.dsh_local_discovery
    ):
        raise RuntimeError("独立版本的数据库、存储或连接配置不一致，已停止启动。")

    for name in (
        ".edition",
        ".server-storage",
        ".instance.lock",
        ".secret",
        ".env",
        "connection.json",
        "logs",
        "desktop",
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


def bind_edition(settings: Settings, profile: str | None) -> EditionProfile | None:
    """The launcher selects an empty or previously bound directory as the working directory."""
    if profile is None:
        if settings.edition_server_storage:
            raise RuntimeError("独立版本的服务端数据库需要版本配置文件。")
        _check_unbound(settings)
        return None

    path = Path(profile)
    if not path.is_absolute() or path.name != "profile.json":
        raise RuntimeError("缺少有效的版本配置文件。")
    try:
        data = EditionProfile.model_validate_json(path.read_bytes())
    except (ValueError, OSError):
        raise RuntimeError("版本配置无效，请检查名称、标识和功能。") from None
    edition = path.parent.name
    root = Path.cwd()
    if (
        data.id != edition
        or os.environ.get("AIM_EDITION_ID", edition) != edition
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
    if settings.edition_server_storage:
        binding = root / ".server-storage"
        # Only OceanBase editions have two vector layouts. Keep existing IDs
        # readable and bind new LanceDB installations to their layout in both
        # the directory and the two VARCHAR(32) ownership records.
        local_vectors = settings.metadata_provider == "oceanbase" and settings.sag_vector_provider == "lancedb"
        if not binding.exists():
            if any(p.name not in {".edition", ".env"} for p in root.iterdir()):
                raise RuntimeError("请为服务端数据库提供新的独立版本目录，不能接管旧目录。")
            with binding.open("x", encoding="ascii") as stream:
                identity = f"ob-lance:{secrets.token_urlsafe(16)}" if local_vectors else secrets.token_hex(16)
                stream.write(identity + "\n")
        identity = binding.read_text(encoding="ascii").strip()
        pattern = r"ob-lance:[A-Za-z0-9_-]{22}" if local_vectors else r"[0-9a-f]{32}"
        if not re.fullmatch(pattern, identity):
            raise RuntimeError("服务端数据库的版本目录标记无效或与向量存储配置不匹配。请检查原配置。")
    return data


def check_document_paths(upload_dir: str, records: Iterable[tuple[str, str]]) -> None:
    """A copied database can still point at the original installation's files."""
    for source_id, recorded in records:
        try:
            _, original = source_location(upload_dir, source_id, recorded)
        except (TypeError, ValueError) as error:
            raise RuntimeError("知识库原件路径不属于本版信源，请核对迁移目录。") from error
        _check_local(original)


def check_job_paths(upload_dir: str, records: Iterable[tuple[str | None, dict, bool]]) -> None:
    """Old jobs can resume parsing or remove candidates even after a document moves."""
    root = absolute_path(upload_dir)
    for source_id, payload, deleting_source in records:
        if deleting_source:
            # DELETE_SOURCE keeps target_source_id after the FK is cleared.
            target_id = payload.get("target_source_id")
            if source_id and target_id and target_id != source_id:
                raise RuntimeError("历史任务删除目标与信源不符，请核对迁移目录。")
            source_id = source_id or target_id
        artifact = payload.get("input_artifact") or {}
        request = payload.get("process_request") or {}
        original = (request.get("source") or {}).get("original_file") or {}
        files = (
            payload.get("previous_storage_path"), artifact.get("path"), artifact.get("directory"),
            original.get("path"), (payload.get("parsed_artifact") or {}).get("path"),
            (payload.get("document_parser") or {}).get("cache_path"),
            *(payload.get("artifact_paths") or []),
        )
        directories = payload.get("candidate_directories") or []
        for index, value in enumerate((*files, *directories)):
            if not value:
                continue
            try:
                if not isinstance(value, str) or ".." in Path(value).parts:
                    raise ValueError
                if source_id is None:
                    target = absolute_path(value)
                    if len(target.relative_to(root).parts) < 2:
                        raise ValueError
                else:
                    base, target = source_location(upload_dir, source_id, value)
                    if target == base and not (deleting_source and index >= len(files)):
                        raise ValueError
            except (TypeError, ValueError) as error:
                raise RuntimeError("历史任务路径不属于本版信源，请核对迁移目录。") from error
            _check_local(target)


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
