"""Render the deployment settings with Compose itself. No Docker daemon is needed."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from sag_api.core.config import Settings

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def compose():
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose is unavailable")
    return ["docker", "compose", "-f", str(ROOT / "compose.yaml")]


def _render(compose, env_file, monkeypatch, **overrides):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SAG_", "COMPOSE_"))}
    env.update(HTTP_PROXY="http://127.0.0.1:7890", HTTPS_PROXY="http://127.0.0.1:7890", **overrides)
    output = subprocess.check_output([*compose, "--env-file", str(env_file), "config", "--format", "json"], env=env)
    api = json.loads(output)["services"]["api"]
    for key, value in api["environment"].items():
        if key.startswith("SAG_"):
            monkeypatch.setenv(key, value)
    return api, Settings(_env_file=None)


@pytest.mark.parametrize("use_template", [False, True])
def test_compose_defaults(compose, tmp_path, monkeypatch, use_template):
    empty = tmp_path / "empty.env"
    empty.touch()
    api, settings = _render(compose, ROOT / ".env.example" if use_template else empty, monkeypatch)
    assert settings.mineru_poll_timeout == 7200
    assert settings.embedding_model == "qwen3-vl-embedding"
    assert settings.effective_embedding_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert settings.effective_embedding_schema_dimensions == settings.effective_embedding_request_dimensions == 2560
    assert settings.embedding_max_tokens == (8192 if use_template else 512)
    assert settings.chat_image_dual_recall is False
    assert settings.chat_image_verification == "legacy"
    assert settings.llm_extra_body is None
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert api["environment"][name] == ""


def test_compose_forwards_image_search_settings(compose, tmp_path, monkeypatch):
    env_file = tmp_path / "images.env"
    env_file.write_text("SAG_CHAT_IMAGE_DUAL_RECALL=true\nSAG_CHAT_IMAGE_VERIFICATION=graded\n")
    api, settings = _render(compose, env_file, monkeypatch)
    assert api["environment"]["SAG_CHAT_IMAGE_DUAL_RECALL"] == "true"
    assert api["environment"]["SAG_CHAT_IMAGE_VERIFICATION"] == "graded"
    assert settings.chat_image_dual_recall is True
    assert settings.chat_image_verification == "graded"


def test_compose_explicit_proxy_and_overrides(compose, tmp_path, monkeypatch):
    env_file = tmp_path / "custom.env"
    env_file.write_text('SAG_EMBEDDING_SCHEMA_DIMENSIONS=1536\nSAG_LLM_EXTRA_BODY={"reasoning_effort":"high"}\n')
    api, settings = _render(compose, env_file, monkeypatch, SAG_HTTP_PROXY="http://proxy:8888", SAG_NO_PROXY="intranet")
    assert settings.effective_embedding_schema_dimensions == settings.effective_embedding_request_dimensions == 1536
    assert settings.llm_extra_body == {"reasoning_effort": "high"}
    env = api["environment"]
    assert env["HTTP_PROXY"] == env["http_proxy"] == "http://proxy:8888"
    assert env["NO_PROXY"] == env["no_proxy"] == "intranet"
    probe = api["healthcheck"]["test"]
    assert probe[probe.index("--noproxy") + 1] == "*"


def test_compose_preserves_legacy_empty_dimensions(compose, tmp_path, monkeypatch):
    env_file = tmp_path / "old.env"
    env_file.write_text("SAG_EMBEDDING_MODEL=Qwen/Qwen3-Embedding-4B\nSAG_EMBEDDING_DIMENSIONS=\n")
    _, settings = _render(compose, env_file, monkeypatch)
    assert settings.effective_embedding_schema_dimensions == settings.effective_embedding_request_dimensions == 1024
