"""Bind AIM's active vector generation to the engine's image index."""

from __future__ import annotations

from pathlib import Path
from types import EllipsisType
from uuid import UUID

from aimlab.sag.config import LanceDBVectorConfig, PgVectorConfig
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
from aimlab.sag.multimodal.lance import LanceImageStore, image_table_dimensions, image_table_schema
from aimlab.sag.multimodal.postgres import PgImageStore

from sag_api.core.config import Settings
from sag_api.sag.config_builder import _build_vector
from sag_api.sag.vector_generation import generation_name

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
    return LanceImageStore(_lancedb_dir(data_dir, generation)).connect()


def _open_image_table(data_dir: str, generation: str | None = None):
    return LanceImageStore(_lancedb_dir(data_dir, generation)).open_table()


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
    if not data_dir:
        raise ValueError("Missing image index directory")
    return ImageIndex.open(LanceDBVectorConfig(path=str(_lancedb_dir(data_dir, generation))))


def register_image_generation(settings: Settings, generation: str) -> None:
    if _postgres(settings):
        base = PgImageStore(_pg_config(settings, None).connection)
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
    if not _postgres(settings) or not generation or generation == settings.active_vector_generation:
        return True
    base = PgImageStore(_pg_config(settings, None).connection)
    return base.database_exists(generation_name(generation))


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
    settings: Settings | None, data_dir: str, generation: str | None, *, all_generations: bool,
):
    """Clean the owned PG destination and legacy local generations, including parked assets."""
    if settings is not None and _postgres(settings):
        active = generation or settings.active_vector_generation
        yield ImageIndex.open(_pg_config(settings, active))
        if not all_generations:
            return
        # Retiring a generation may have been interrupted by a restart or
        # another reader. Never scan unrelated databases by name prefix.
        base = _pg_config(settings, None)
        if active:
            yield ImageIndex.open(base)
        for name in PgImageStore(base.connection).generation_databases():
            if not name.startswith("aim_vectors_") or (active and name == generation_name(active)):
                continue
            candidate = name.removeprefix("aim_vectors_")
            if generation_name(candidate) == name:
                yield ImageIndex.open(_pg_config(settings, candidate))
    generations = _local_generations(data_dir, generation) if all_generations else (generation,)
    for local in generations:
        yield image_index(data_dir=data_dir, generation=local)
