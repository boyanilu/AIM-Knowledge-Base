"""Keep an OCTX shadow on the source's storage across retries and retirement."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from sag_api.core.config import settings
from sag_api.core.edition import check_engine_override
from sag_api.core.errors import ConflictError
from sag_api.db.models import OctxInstallation, OctxTransfer, Source
from sag_api.enums import OctxInstallationStatus

if TYPE_CHECKING:
    from sag_api.sag import EngineManager


DEFAULT_STORAGE = "default"


def storage_directory(source: Source | None, engine_manager: EngineManager | None) -> Path | None:
    """Only SQLite and LanceDB depend on the worker's filesystem."""
    config = getattr(engine_manager, "settings", settings)
    if (config.sag_relational_provider or "sqlite") != "sqlite" and config.sag_vector_provider != "lancedb":
        return None
    overrides = (source.config or {}).get("engine") if source is not None else None
    custom = (overrides or {}).get("data_dir")
    if custom:
        check_engine_override(config, custom)
    return Path(custom or config.data_dir).resolve()


def storage_fingerprint(source: Source | None, engine_manager: EngineManager | None) -> str:
    """A default workspace can move. Only persist a digest for independent storage."""
    directory = storage_directory(source, engine_manager)
    if directory is None or directory == storage_directory(None, engine_manager):
        return DEFAULT_STORAGE
    return hashlib.sha256(os.path.normcase(str(directory)).encode()).hexdigest()


def require_octx_storage_binding(
    source: Source,
    installations: Iterable[OctxInstallation],
    transfers: Iterable[OctxTransfer],
    engine_manager: EngineManager | None,
) -> None:
    """Refuse ambiguous deletion. Legacy imports only wrote to the default directory."""
    expected = storage_fingerprint(source, engine_manager)
    collected = set()
    unverified = set()
    for installation in installations:
        if installation.status is OctxInstallationStatus.GC:
            collected.add(installation.sag_source_config_id)
        else:
            unverified.add(installation.sag_source_config_id)
    for transfer in transfers:
        saved = transfer.checkpoint or {}
        partition = saved.get("source_config_id")
        if not partition or partition in collected:
            continue
        if transfer.target_source_id != source.id or saved.get("storage_fingerprint", DEFAULT_STORAGE) != expected:
            raise ConflictError("OCTX partition storage binding changed or is unknown")
        unverified.discard(partition)
    if unverified and expected != DEFAULT_STORAGE:
        raise ConflictError("OCTX installation has no verified storage binding")
