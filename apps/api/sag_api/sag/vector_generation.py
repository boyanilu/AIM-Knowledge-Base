"""File cleanup for local vectors. The engine owns server generations."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from aimlab.sag.storage import (
    discard_vector_generation,
)
from aimlab.sag.storage import (
    prepare_vector_generation as prepare_sql_destination,
)
from aimlab.sag.storage import (
    vector_generation_name as generation_name,
)

__all__ = ["discard_destination", "generation_name", "prepare_sql_destination"]


async def discard_destination(base, generation: str | None, data_dirs, *, active_generation: str | None = None):
    local_name = await discard_vector_generation(base, generation, active_generation=active_generation)
    if local_name is None:
        return
    for data_dir in set(data_dirs):
        root = Path(data_dir).resolve()
        if generation is not None:
            root = root / "vector-generations"
        target = root / local_name
        if target.exists():
            if target.resolve().parent != root or target.is_symlink():
                raise ValueError("Unexpected vector generation directory")
            await asyncio.to_thread(shutil.rmtree, target)
