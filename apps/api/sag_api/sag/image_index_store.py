"""Bind AIM's active vector generation to the engine's image index."""

from __future__ import annotations

from pathlib import Path
from types import EllipsisType
from uuid import UUID

from aimlab.sag.config import ElasticsearchVectorConfig, LanceDBVectorConfig, OceanBaseVectorConfig, PgVectorConfig
from aimlab.sag.exceptions import DatabaseError
from aimlab.sag.multimodal import (
    IMAGE_BATCH_SIZE,
    IMAGE_TABLE_NAME,
    ImageIndex,
    ImageIndexDimensionMismatch,
    ImageIndexSchemaMismatch,
    ImageScope,
    valid_image_vector,
)

from sag_api.core.config import Settings
from sag_api.sag.config_builder import _build_vector
from sag_api.sag.vector_generation import generation_name

image_table_schema = ImageIndex.lance_table_schema
image_table_dimensions = ImageIndex.lance_table_dimensions

# A failed import must not allow an ordinary write to create an empty migration
# marker. Keep other databases, text search and a full rebuild available.
_blocked: set[tuple[str, int, str]] = set()

__all__ = [
    "IMAGE_BATCH_SIZE", "IMAGE_TABLE_NAME", "DatabaseError", "ImageIndex", "ImageIndexDimensionMismatch",
    "ImageIndexSchemaMismatch", "ImageScope", "image_index", "image_table_dimensions",
    "image_table_schema", "valid_image_vector",
]


def _lancedb_dir(data_dir: str, generation: str | None = None) -> Path:
    if generation:
        return Path(data_dir) / "vector-generations" / generation_name(generation)
    return Path(data_dir) / "lancedb"


def _open_lancedb(data_dir: str, generation: str | None = None):
    return ImageIndex.connect_lance(_lancedb_dir(data_dir, generation))


def _open_image_table(data_dir: str, generation: str | None = None):
    return ImageIndex.open_lance_table(_lancedb_dir(data_dir, generation))


def _postgres(settings: Settings | None) -> bool:
    return getattr(settings, "sag_vector_provider", None) == "pgvector"


def _pg_config(settings: Settings, generation: str | None) -> PgVectorConfig:
    # The same generation database as chunks and graph vectors. Image assets are
    # shared across sources, independent of per-source data_dir overrides.
    target = settings.model_copy(update={"active_vector_generation": generation})
    config = _build_vector(target, settings.effective_data_dir)
    if not isinstance(config, PgVectorConfig):
        raise ValueError("Expected a pgvector image destination")
    return config


def _server_index(settings: Settings, generation: str | None) -> ImageIndex:
    if _postgres(settings):
        return ImageIndex.open(_pg_config(settings, generation))
    # Always keep the owner database separate from the generation name. This
    # lets the engine identify interrupted rebuilds owned by this deployment.
    base = settings.model_copy(update={"active_vector_generation": None})
    config = _build_vector(base, settings.effective_data_dir)
    if not isinstance(config, (ElasticsearchVectorConfig, OceanBaseVectorConfig)):
        raise ValueError("Expected an Elasticsearch or OceanBase image destination")
    return ImageIndex.open(config, generation=generation_name(generation) if generation else None)


def image_index(
    settings: Settings | None = None, *, data_dir: str | None = None, generation: str | None | EllipsisType = ...,
) -> ImageIndex:
    # Explicit None is the original database, even if the active pointer moves.
    if generation is ...:
        generation = getattr(settings, "active_vector_generation", None)
    if settings is not None:
        data_dir = data_dir or settings.effective_data_dir
        if _postgres(settings):
            config = _pg_config(settings, generation)
            db = config.connection
            if (db.host, db.port, db.database) in _blocked:
                raise DatabaseError("旧图片向量迁移未完成，请检查存储后重启或重建全部向量")
            return ImageIndex.open(config)
        if getattr(settings, "sag_vector_provider", None) in {"es", "oceanbase"}:
            return _server_index(settings, generation)
    if not data_dir:
        raise ValueError("Missing image index directory")
    return ImageIndex.open(LanceDBVectorConfig(path=str(_lancedb_dir(data_dir, generation))))


def register_image_generation(settings: Settings, generation: str) -> None:
    if _postgres(settings):
        base = _server_index(settings, None)
        if not base.register_generation(generation_name(generation)):
            raise DatabaseError("图片向量目标库不存在")


def _copy_legacy(settings: Settings, config: PgVectorConfig) -> int:
    generation = settings.active_vector_generation
    if generation:
        register_image_generation(settings, generation)
    root = _lancedb_dir(settings.effective_data_dir, generation)
    try:
        (root / f"{IMAGE_TABLE_NAME}.lance").stat()
    except FileNotFoundError:
        return 0
    # The original stays readable for rollback. The PG table is the migration
    # marker even after deleting its last row. Never re-import based on row count.
    return ImageIndex.open(config).migrate_lance(root)


def migrate_legacy_images(settings: Settings) -> int:
    """Upgrade one owned database before allowing jobs to write to it."""
    if not _postgres(settings):
        return 0
    config = _pg_config(settings, settings.active_vector_generation)
    db = config.connection
    key = (db.host, db.port, db.database)
    try:
        copied = _copy_legacy(settings, config)
    except Exception:
        _blocked.add(key)
        raise
    _blocked.discard(key)
    return copied


def resume_image_generation(settings: Settings, generation: str) -> None:
    """Recover already paid batches of an interrupted pre-upgrade full reset."""
    if _postgres(settings) and generation_exists(settings, generation):
        migrate_legacy_images(settings.model_copy(update={"active_vector_generation": generation}))


def generation_exists(settings: Settings, generation: str | None) -> bool:
    """A full reset previews a new database before its creation. Do not create it on read."""
    if not generation or generation == settings.active_vector_generation:
        return True
    if getattr(settings, "sag_vector_provider", None) in {"pgvector", "oceanbase"}:
        return _server_index(settings, None).database_exists(generation_name(generation))
    return True


def _local_generations(data_dir: str, generation: str | None):
    yield None
    active = UUID(generation) if generation else None
    if active:
        yield str(active)
    root = Path(data_dir) / "vector-generations"
    if not root.is_dir():
        return
    for entry in sorted(root.iterdir(), key=lambda path: path.name):
        if not entry.name.startswith("aim_vectors_") or not entry.is_dir() or entry.is_symlink():
            continue
        try:
            candidate = UUID(entry.name.removeprefix("aim_vectors_"))
        except ValueError:
            continue
        if candidate != active:
            yield str(candidate)


def deletion_indexes(
    settings: Settings | None, data_dir: str, generation: str | None | EllipsisType = ..., *, all_generations: bool,
):
    """Clean owned generations, including parked assets and interrupted rebuilds."""
    if not all_generations:
        yield image_index(settings, data_dir=data_dir, generation=generation)
        return
    if generation is ...:
        generation = None
    if settings is not None and getattr(settings, "sag_vector_provider", None) in {"pgvector", "es", "oceanbase"}:
        active = generation or settings.active_vector_generation
        yield _server_index(settings, active)
        # Retiring a generation may have been interrupted by a restart or
        # another reader. Never scan unrelated databases by name prefix.
        base = _server_index(settings, None)
        if active:
            yield base
        for name in base.generation_names():
            if not name.startswith("aim_vectors_") or (active and name == generation_name(active)):
                continue
            try:
                candidate = UUID(name.removeprefix("aim_vectors_")).hex
            except ValueError:
                continue
            if generation_name(candidate) == name:
                yield _server_index(settings, candidate)
        if not _postgres(settings):
            return
    for local in _local_generations(data_dir, generation):
        # Do not open LanceDB just to scan a generation that was never created.
        try:
            _lancedb_dir(data_dir, local).stat()
        except FileNotFoundError:
            continue
        yield image_index(data_dir=data_dir, generation=local)
