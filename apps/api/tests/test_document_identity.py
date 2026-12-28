"""Application inputs remain independent of engine confirmation and checkpoint selection."""

from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from aimlab.sag.exceptions import ServiceUnavailableError as EngineUnavailable

from sag_api.core.config import Settings
from sag_api.core.errors import ServiceUnavailableError
from sag_api.sag import document_identity
from sag_api.sag.config_builder import build_engine_config


async def test_document_confirmation_keeps_parser_policy_and_linked_image_identity(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None,
        data_dir=str(tmp_path / "engine"),
        upload_dir=str(tmp_path),
        document_chunk_max_tokens=600,
        document_extraction_profile="concise",
        llm_provider="openai",
        llm_extra_body={"feature": "on"},
    )
    config = build_engine_config(settings)
    path = tmp_path / "reading.md"
    path.write_text("![图](sensor.png)", encoding="utf-8")
    image = tmp_path / "sensor.png"
    image.write_bytes(b"original")
    engine = AsyncMock(return_value="a" * 64)
    monkeypatch.setattr(document_identity, "document_configuration_digest", engine)

    async def current():
        return await document_identity.document_processing_identity(config, settings, "source", str(path))

    saved = await current()
    assert saved["original_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert saved["configuration_digest"] == "a" * 64
    assert engine.await_args.args == (config, "source")
    options = engine.await_args.kwargs
    assert options["chunking"].max_tokens == 600
    assert options["extraction"].limits.max_entities_per_event == 8
    assert options["adapters"] is not None
    assert options["additional_inputs"] == {
        "extra_body": {"feature": "on"},
        "responses": None,
        "parser": document_identity.document_parser_identity(str(path), settings),
    }
    assert document_identity.processing_identity_restart_reason(saved, await current()) is None
    image.write_bytes(b"updated")
    changed = await current()
    assert changed["original_sha256"] == saved["original_sha256"]
    assert document_identity.processing_identity_restart_reason(saved, changed) == "resume_input_changed"
    engine.return_value = "b" * 64
    assert (
        document_identity.processing_identity_restart_reason(saved, await current()) == "resume_configuration_changed"
    )


@pytest.mark.parametrize(
    ("component", "message"),
    [("entity_contract", "处理配置暂不可读取"), ("model_identity", "当前模型适配器未提供处理身份")],
)
async def test_document_confirmation_errors_keep_business_messages(tmp_path, monkeypatch, component, message):
    settings = Settings(_env_file=None, data_dir=str(tmp_path / "engine"), upload_dir=str(tmp_path))
    path = tmp_path / "reading.txt"
    path.write_text("sample", encoding="utf-8")
    error = EngineUnavailable("backend unavailable", details={"component": component})
    monkeypatch.setattr(document_identity, "document_configuration_digest", AsyncMock(side_effect=error))
    with pytest.raises(ServiceUnavailableError, match=message):
        await document_identity.document_processing_identity(
            build_engine_config(settings), settings, "source", str(path)
        )
