"""Inspect fixed-width vector columns without provisioning a store."""

from __future__ import annotations

import asyncio
from pathlib import Path

from aimlab.sag.storage import LanceDBInspection as VectorSchema
from aimlab.sag.storage import inspect_lancedb_indexes, inspect_vector_dimensions, sqlite_has_content

from sag_api.core.config import Settings
from sag_api.sag.config_builder import build_engine_config
from sag_api.sag.image_index_store import _lancedb_dir, image_index


def _exists(path: Path) -> bool:
    # Path.exists() can turn an access failure into a false "empty" result.
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def inspect_lancedb(
    data_dirs: tuple[str, ...], generation: str | None, *, main_only: bool = False,
) -> VectorSchema:
    """Combine all source directories for the active vector generation."""
    widths: set[int] = set()
    populated = False
    for data_dir in data_dirs:
        current = inspect_lancedb_indexes(
            _lancedb_dir(data_dir, generation), include_images=not main_only, max_dimensions=8192,
        )
        widths.update(current.dimensions)
        populated = populated or current.populated
    return VectorSchema(frozenset(widths), populated)


async def inspect_server_dimensions(target: Settings) -> frozenset[int]:
    """Inspect the active generation even when the configured model width is wrong."""
    widths = await inspect_vector_dimensions(build_engine_config(target))
    image_width = await asyncio.to_thread(image_index(target).dimensions, strict=True)
    if image_width is not None:
        widths = widths.union({image_width})
    if any(width <= 0 or width > 8192 for width in widths):
        raise ValueError("Unsupported vector column width")
    return widths


def has_relational_content(data_dirs: tuple[str, ...]) -> bool:
    """Include shadow partitions and legacy rows that have no published application document."""
    return any(sqlite_has_content(data_dir) for data_dir in data_dirs)


async def prepare_empty_indexes(target: Settings, data_dirs: tuple[str, ...]) -> None:
    """Create and verify every candidate, including a workspace with no Source rows."""
    from sag_api.sag.vector_reset import initialize_empty_schema, verify_published_vectors

    for data_dir in data_dirs:
        if not target.active_vector_generation or _exists(_lancedb_dir(data_dir, target.active_vector_generation)):
            raise ValueError("Expected a fresh vector generation")
        config = build_engine_config(target, overrides={"data_dir": data_dir})
        await initialize_empty_schema(config)
        await verify_published_vectors(config, None, [])
