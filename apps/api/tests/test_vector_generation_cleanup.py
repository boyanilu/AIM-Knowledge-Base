"""The platform removes only verified local generation paths."""

from pathlib import Path
from uuid import uuid4

import pytest

from sag_api.core.config import Settings
from sag_api.sag.config_builder import build_engine_config
from sag_api.sag.vector_generation import discard_destination, generation_name


async def test_retiring_local_generation_checks_ownership_before_removal(tmp_path, monkeypatch):
    base = build_engine_config(Settings(_env_file=None, data_dir=str(tmp_path), sag_vector_provider="lancedb"))
    active, retired = uuid4().hex, uuid4().hex
    root = tmp_path / "vector-generations"
    current = root / generation_name(active)
    previous = root / generation_name(retired)
    current.mkdir(parents=True)
    previous.mkdir()

    with pytest.raises(ValueError):
        await discard_destination(base, active, [tmp_path], active_generation=active)
    with monkeypatch.context() as patch:
        original = Path.is_symlink
        patch.setattr(Path, "is_symlink", lambda path: path == previous or original(path))
        with pytest.raises(ValueError, match="Unexpected vector generation directory"):
            await discard_destination(base, retired, [tmp_path], active_generation=active)
    assert current.is_dir() and previous.is_dir()
    await discard_destination(base, retired, [tmp_path, tmp_path], active_generation=active)
    assert current.is_dir() and not previous.exists()
