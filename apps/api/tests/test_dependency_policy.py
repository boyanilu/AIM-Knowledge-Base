import re
import tomllib
from importlib.metadata import metadata, version
from pathlib import Path

import yaml


def test_api_and_embedded_runtime_pin_the_same_aim_engine_archive():
    root = Path(__file__).parents[3]
    assert metadata("aimlab-sag")["Author"] == "aimlab"
    pins = set()
    for directory in (
        root / "apps/api",
        root / "integrations/dsh-kg/python/runtime",
        root / "integrations/dsh-kg/packages/dsh-kg/runtime",
    ):
        project = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        assert project["authors"] == [{"name": "aimlab"}]
        lock = tomllib.loads((directory / "uv.lock").read_text(encoding="utf-8"))
        assert all(pkg["name"] != "zleap-sag" for pkg in lock["package"])
        [engine] = [pkg for pkg in lock["package"] if pkg["name"] == "aimlab-sag"]
        assert engine["version"] == version("aimlab-sag") == "0.1.1"
        url = engine["source"]["url"]
        assert re.fullmatch(r"https://github\.com/boyanilu/AIM-Knowledge-Engine/archive/[0-9a-f]{40}\.tar\.gz", url)
        checksum = engine["sdist"]["hash"]
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", checksum)
        pin = f"aimlab-sag @ {url}#{checksum.replace(':', '=')}"
        assert pin in project["dependencies"]
        pins.add(pin)
        postgres = [f"aimlab-sag[postgres]=={engine['version']}"]
        if project["name"] == "sag-api":
            postgres.insert(0, "asyncpg>=0.29")
            for extra in ("es", "mysql"):
                assert project["optional-dependencies"][extra] == [f"aimlab-sag[{extra}]=={engine['version']}"]
        assert project["optional-dependencies"]["postgres"] == postgres
    assert len(pins) == 1


def test_compose_healthcheck_allows_large_storage_upgrade_to_finish():
    compose = yaml.safe_load((Path(__file__).parents[3] / "compose.yaml").read_text())
    healthcheck = compose["services"]["api"]["healthcheck"]

    assert healthcheck["start_period"] == "60s"
    assert healthcheck["retries"] >= 480
