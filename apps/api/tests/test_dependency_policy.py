import re
import tomllib
from importlib.metadata import metadata, version
from pathlib import Path

import yaml


def test_api_and_embedded_runtime_pin_the_same_engine_revision():
    root = Path(__file__).parents[3]
    assert metadata("aimlab-sag")["Author"] == "aimlab"
    pins = set()
    for directory in (
        root / "apps/api",
        root / "integrations/dsh-kg/python/runtime",
        root / "integrations/dsh-kg/packages/dsh-kg/runtime",
    ):
        manifest = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))
        project = manifest["project"]
        assert project["authors"] == [{"name": "aimlab"}]
        lock = tomllib.loads((directory / "uv.lock").read_text(encoding="utf-8"))
        assert all(pkg["name"] != "zleap-sag" for pkg in lock["package"])
        [engine] = [pkg for pkg in lock["package"] if pkg["name"] == "aimlab-sag"]
        assert engine["version"] == version("aimlab-sag") == "0.1.3"
        assert f"aimlab-sag=={engine['version']}" in project["dependencies"]
        assert engine["source"] == manifest["tool"]["uv"]["sources"]["aimlab-sag"]
        url = engine["source"]["url"]
        assert re.fullmatch(r"https://github\.com/boyanilu/AIM-Knowledge-Engine/archive/[0-9a-f]{40}\.tar\.gz", url)
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", engine["sdist"]["hash"])
        pins.add((url, engine["sdist"]["hash"]))
        postgres = [f"aimlab-sag[postgres]=={engine['version']}"]
        extras = {"dm": "dm", "opengauss": "opengauss"}
        if project["name"] == "sag-api":
            postgres.insert(0, "asyncpg>=0.29")
            extras.update(es="es", mysql="mysql")
        else:
            extras.update(oceanbase="mysql")
        for extra, driver in extras.items():
            assert project["optional-dependencies"][extra] == [f"aimlab-sag[{driver}]=={engine['version']}"]
        assert project["optional-dependencies"]["postgres"] == postgres
    assert len(pins) == 1


def test_compose_healthcheck_allows_large_storage_upgrade_to_finish():
    compose = yaml.safe_load((Path(__file__).parents[3] / "compose.yaml").read_text())
    healthcheck = compose["services"]["api"]["healthcheck"]

    assert healthcheck["start_period"] == "60s"
    assert healthcheck["retries"] >= 480
