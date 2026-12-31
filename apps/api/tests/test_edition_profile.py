"""The process selects its product before registering routes or opening the library."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sag_api.client_access.allowlist import client_allowed, is_write
from sag_api.core.config import settings
from sag_api.core.edition import EditionProfile, check_document_paths, check_job_paths
from sag_api.core.paths import storage_id

PROFILES = Path(__file__).resolve().parents[3] / "editions"


def profile(name: str) -> EditionProfile:
    return EditionProfile.model_validate_json((PROFILES / name / "profile.json").read_bytes())


def test_pcd_is_read_only_on_the_client_interface_and_only_enabled_for_the_aircraft_profile(monkeypatch):
    endpoint = "/client/v1/api/manufacturing/pcd"
    for value in (None, profile("default"), profile("a"), profile("b")):
        monkeypatch.setattr(settings, "_edition", value)
        assert client_allowed("POST", endpoint + "/search") == (settings.edition_id == "b")
        assert not client_allowed("GET", endpoint + "/search")
        assert not client_allowed("POST", endpoint + "/index")
        assert not client_allowed("GET", endpoint + "/source/index/page")
        assert not client_allowed("GET", endpoint + "/source/index/rows/1/preview")
        assert client_allowed("POST", "/client/v1/api/search")
    assert not is_write("POST", "/manufacturing/pcd/search")


def test_only_public_configuration_and_known_features_are_accepted():
    original = profile("b").model_dump()
    both = EditionProfile.model_validate({**original, "features": ["pcd", "jev"]})
    assert both.features == ("pcd", "jev")
    for change in ({"features": ["unknown"]}, {"features": ["pcd", "pcd"]},
                   {"web": " "}, {"token": "private"}, {"id": "../a"}):
        with pytest.raises(ValueError):
            EditionProfile.model_validate_json(json.dumps({**original, **change}))


@pytest.mark.parametrize("name", ["default", "a", "b"])
async def test_saved_scoring_configuration_only_applies_to_enabled_editions(monkeypatch, name):
    from sag_api.core.errors import ConfigurationError
    from sag_api.sag.config_builder import build_engine_config
    from sag_api.sag.engine_manager import EngineManager
    from sag_api.services.settings_service import apply_overrides
    from sag_api.tools.builtin import knowledge_search_strategy

    monkeypatch.setattr(settings, "_edition", profile(name))
    active = settings.model_copy(update={"search_strategy": "multi_es_fast", "jev_endpoint": None})
    saved = {"search_strategy": "multi_jev", "jev_endpoint": "https://example.test/score", "search_top_k": 7}
    apply_overrides(active, saved)
    enabled = name == "default"
    assert active.search_top_k == 7
    assert active.search_strategy == ("multi_jev" if enabled else "multi_es_fast")
    assert (build_engine_config(active).jev is not None) is enabled
    assert knowledge_search_strategy(saved, active) == ("multi_jev" if enabled else "vector")
    report = await EngineManager.inspect_strategies(active)
    assert ("multi_jev" in report["enabled"]) is enabled
    assert "multi_jev" not in report["disabled"]
    if not enabled:
        with pytest.raises(ConfigurationError, match="不支持"):
            await EngineManager.require_jev_capabilities(active)


def test_originals_must_belong_to_this_library_and_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = "3cba20d38bda44c290fcbe3dc307b401"
    base = Path("uploads", storage_id(source))
    base.mkdir(parents=True)
    file = base / "sample.pdf"
    file.write_bytes(b"test")
    root = str(tmp_path / "uploads")
    for name in (file, file.absolute(), Path("uploads", source, "old.pdf")):
        check_document_paths(root, [(source, str(name))])
    for wrong in (tmp_path.parent / "b" / file, "uploads/another/doc.pdf", base / ".." / "another/doc.pdf"):
        with pytest.raises(RuntimeError, match="本版信源"):
            check_document_paths(root, [(source, str(wrong))])
    (base / "copy.pdf").hardlink_to(file)
    with pytest.raises(RuntimeError, match="共享文件"):
        check_document_paths(root, [(source, str(file))])


def test_historical_cleanup_and_resume_paths_are_confined_even_after_source_deletion(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = str(tmp_path / "uploads")
    old = str(tmp_path.parent / "a" / "uploads" / "source" / "file.pdf")
    check_job_paths(root, [
        ("source", {"input_artifact": {"path": "uploads/source/file.pdf"}, "parsed_artifact": {"path": None}}, False),
        (None, {"artifact_paths": ["uploads/retired/file.pdf"]}, False),
        (None, {"target_source_id": "retired", "candidate_directories": ["uploads/retired"]}, True),
    ])
    for record in (
        {"previous_storage_path": old}, {"input_artifact": {"path": old}},
        {"input_artifact": {"directory": old}}, {"process_request": {"source": {"original_file": {"path": old}}}},
        {"parsed_artifact": {"path": old}}, {"document_parser": {"cache_path": old}},
        {"artifact_paths": ["uploads/source/file.pdf", old]}, {"candidate_directories": [old]},
        {"candidate_directories": ["uploads/source"]},
    ):
        for source in ("source", None):
            with pytest.raises(RuntimeError, match="历史任务路径"):
                check_job_paths(root, [(source, record, False)])
    for record in ({"artifact_paths": ["uploads/source"]}, {"candidate_directories": ["uploads/other"]}):
        with pytest.raises(RuntimeError, match="历史任务路径"):
            check_job_paths(root, [(None, {**record, "target_source_id": "source"}, True)])


@pytest.mark.asyncio
@pytest.mark.parametrize("edition", ["a", "b", "default"])
async def test_brand_migration_only_renames_an_untouched_legacy_default(monkeypatch, edition):
    from sag_api.db.models import Agent
    from sag_api.services import agent_domain

    active = profile(edition)
    monkeypatch.setattr(settings, "_edition", active)
    monkeypatch.setattr(agent_domain, "DEFAULT_AGENT_NAME", active.web)
    default = {"greeting": "我在。上传资料到知识库，或直接问我任何问题。", "system_prompt": ""}
    session = AsyncMock()
    for name in {active.agent, "AIDesigner", "AIMworker"}:
        session.scalar.return_value = Agent(name=name, is_default=True, avatar="AI", persona=dict(default))
        agent = await agent_domain.get_default_agent(session)
        assert (agent.name, agent.avatar, agent.persona) == (active.web, "AI", default)
        await agent_domain.get_default_agent(session)
        session.commit.assert_awaited_once()
        session.reset_mock()

        session.get.return_value = agent
        await agent_domain.update_agent(session, "existing", name=name, persona=dict(default))
        session.reset_mock()
        assert (await agent_domain.get_default_agent(session)).name == name
        session.commit.assert_not_awaited()

    for name, avatar, persona in (
        ("Alice", "AI", default),
        (active.agent, "HQ", default),
        (active.agent, "AI", {**default, "system_prompt": "Custom instructions"}),
        ("AIDesigner", "AI", {**default, "greeting": "Custom greeting"}),
        ("AIMworker", "AI", {**default, "tools": ["echo"]}),
    ):
        session.scalar.return_value = Agent(name=name, is_default=True, avatar=avatar, persona=dict(persona))
        agent = await agent_domain.get_default_agent(session)
        assert (agent.name, agent.avatar, agent.persona) == (name, avatar, persona)
    session.commit.assert_not_awaited()
