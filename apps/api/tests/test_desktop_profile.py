"""Defaults for the managed Windows profile, without touching the developer environment."""

import os

import pytest

from sag_api.core.config import Settings
from sag_api.desktop import _initialize_windows_profile


@pytest.fixture(autouse=True)
def isolated_desktop_environment(monkeypatch):
    for name in list(os.environ):
        if name.startswith("SAG_"):
            monkeypatch.delenv(name)


def test_fresh_windows_profile_defaults_and_user_edits(tmp_path):
    _initialize_windows_profile(tmp_path)
    path = tmp_path / ".env"
    settings = Settings(_env_file=path)
    assert settings.max_upload_mb == 256
    assert settings.mineru_poll_timeout == 7200
    assert not settings.mineru_allow_private_base_url
    assert settings.embedding_model == "qwen3-vl-embedding"
    assert settings.embedding_max_tokens == 8192
    assert settings.effective_embedding_schema_dimensions == settings.effective_embedding_request_dimensions == 2560
    assert settings.effective_embedding_api_key is None
    path.write_text("SAG_MAX_UPLOAD_MB=80\nSAG_EMBEDDING_MAX_TOKENS=512\n", encoding="utf-8")
    _initialize_windows_profile(tmp_path)
    assert Settings(_env_file=path).max_upload_mb == 80
    assert Settings(_env_file=path).embedding_max_tokens == 512


def test_existing_data_keeps_its_vector_space(tmp_path):
    (tmp_path / ".data").mkdir()
    _initialize_windows_profile(tmp_path)
    assert not (tmp_path / ".env").exists()


def test_installed_profile_distinguishes_an_empty_install_from_an_existing_library(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("SAG_DATA_DIR", "../data/engine")
    _initialize_windows_profile(config)
    assert (config / ".env").exists()
    (config / ".env").unlink()
    (data / "sag.db").touch()
    _initialize_windows_profile(config)
    assert not (config / ".env").exists()


def test_inherited_credentials_do_not_get_an_implicit_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("SAG_EMBEDDING_API_KEY", "private")
    _initialize_windows_profile(tmp_path)
    assert "EMBEDDING" not in (tmp_path / ".env").read_text(encoding="utf-8")
