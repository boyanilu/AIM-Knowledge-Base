"""Business confirmation identities; the engine owns checkpoint eligibility."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from aimlab.sag import EngineConfig, document_configuration_digest
from aimlab.sag.exceptions import ServiceUnavailableError as EngineUnavailable

from sag_api.core.config import Settings
from sag_api.core.errors import ServiceUnavailableError
from sag_api.core.paths import checked_image_stat, long_path, resolved_path
from sag_api.core.responses import Config as ResponsesConfig
from sag_api.parsing.mineru_artifacts import markdown_image_paths
from sag_api.parsing.service import document_parser_identity
from sag_api.parsing.text import decode_markdown_bytes
from sag_api.sag.adapters import build_adapters
from sag_api.sag.incremental_processor import document_chunk_options, document_extraction_options


def configured_extraction_model(settings: Settings) -> dict[str, str]:
    return {"provider": settings.llm_provider, "model": settings.llm_model}


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with long_path(path).open("rb") as file:
        while block := file.read(64 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _input_identity(path: str, upload_dir: str) -> dict:
    original = Path(path)
    identity = {"format": original.suffix.lower(), "sha256": _file_digest(original)}
    if original.suffix.lower() not in {".md", ".markdown"}:
        return identity
    content = decode_markdown_bytes(long_path(original).read_bytes())
    root = resolved_path(original).parent
    images = {}
    paths = markdown_image_paths(content, original, shared=root.parent == resolved_path(upload_dir))
    for path in paths:
        if path.reference in images:
            continue
        image = root / path.relative
        try:
            checked_image_stat(image)
        except FileNotFoundError:
            # A standalone upload may reference optional table or HTML images.
            if not path.required:
                continue
            raise
        images[path.reference] = _file_digest(image)
    identity["images"] = images
    return identity


def _responses_identity(settings: Settings) -> dict | None:
    if settings.llm_provider != "responses":
        return None
    config = ResponsesConfig.from_settings(settings)
    return {
        "provider": config.provider, "endpoint": config.endpoint, "send_temperature": config.send_temperature,
        "thinking_rules": {model: dict(rule) for model, rule in config.thinking_rules.items()},
    }


async def document_processing_identity(
    config: EngineConfig, settings: Settings, source_config_id: str, path: str,
) -> dict[str, str]:
    raw = await asyncio.to_thread(_input_identity, path, settings.upload_dir)
    extraction = document_extraction_options(
        config.language, max_concurrency=1,
        max_entities_per_event=8 if settings.document_extraction_profile == "concise" else 20,
    )
    try:
        configuration_digest = await document_configuration_digest(
            config, source_config_id,
            chunking=document_chunk_options(path, settings.document_chunk_mode, settings.document_chunk_max_tokens),
            extraction=extraction, adapters=build_adapters(),
            additional_inputs={
                "extra_body": settings.llm_extra_body,
                "responses": _responses_identity(settings),
                "parser": document_parser_identity(path, settings),
            },
        )
    except EngineUnavailable as exc:
        if exc.details.get("component") == "model_identity":
            raise ServiceUnavailableError("当前模型适配器未提供处理身份，无法确认重跑") from None
        raise ServiceUnavailableError("处理配置暂不可读取，请在引擎存储可用后重试") from None
    return {
        "configuration_digest": configuration_digest,
        "input_digest": _digest(raw),
        "original_sha256": raw["sha256"],
    }


def processing_identity_restart_reason(saved: dict[str, str], current: dict[str, str]) -> str | None:
    if saved["configuration_digest"] != current["configuration_digest"]:
        return "resume_configuration_changed"
    if saved["input_digest"] != current["input_digest"]:
        return "resume_input_changed"
    return None
