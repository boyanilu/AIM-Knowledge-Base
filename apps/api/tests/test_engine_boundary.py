"""Keep engine imports inside the SAG adapter and on its public interfaces."""

import ast
from importlib import import_module
from importlib.util import resolve_name
from pathlib import Path
from types import ModuleType

import pytest

_API = Path(__file__).resolve().parents[1]
_PUBLIC = {
    "aimlab.sag", "aimlab.sag.config", "aimlab.sag.core.adapters", "aimlab.sag.exceptions",
    "aimlab.sag.multimodal", "aimlab.sag.operations", "aimlab.sag.partitions", "aimlab.sag.pipeline",
    "aimlab.sag.readers", "aimlab.sag.storage", "aimlab.sag.vector_rebuild",
}
# Live requests must hold a manager lease while using storage and model clients.
_UNLEASED = {"_vector_store", "get_vector_store", "get_sag_session_factory", "get_sag_embedding"}


def _check_export(module, member):
    if f"{module}.{member}" in _PUBLIC:
        return
    package = import_module(module)
    target = getattr(package, member, None)
    assert not member.startswith("_") and target is not None and not isinstance(target, ModuleType), (module, member)
    if hasattr(package, "__all__"):
        assert member in package.__all__, (module, member)
    else:
        # Avoid importing internal ORM models incidentally visible on a public module.
        assert getattr(target, "__module__", module) == module, (module, member)


def _imports(source, package):
    tree = ast.parse(source)
    aliases = {}
    loaders = {"__import__", "import_module"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            name = resolve_name("." * node.level + (node.module or ""), package)
            yield name
            for item in node.names:
                full = f"{name}.{item.name}"
                if name in {"sag_api", "aimlab"}:
                    yield full
                if name in _PUBLIC:
                    _check_export(name, item.name)
                if full in _PUBLIC:
                    aliases[item.asname or item.name] = full
                if full in {"importlib.import_module", "builtins.__import__"}:
                    loaders.add(item.asname or item.name)
        elif isinstance(node, ast.Import):
            for item in node.names:
                yield item.name
                if item.name in _PUBLIC or item.name in {"aimlab", "sag_api"}:
                    aliases[item.asname or item.name] = item.name

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in _UNLEASED, (package, node.lineno, node.attr)
        if aliases and isinstance(node, ast.Attribute) and isinstance(node.value, (ast.Name, ast.Attribute)):
            name = ast.unparse(node.value)
            root, dot, rest = name.partition(".")
            owner = aliases[root] + dot + rest if root in aliases else aliases.get(name)
            if owner in _PUBLIC:
                _check_export(owner, node.attr)
            elif owner in {"aimlab", "sag_api"}:
                yield f"{owner}.{node.attr}"
        if isinstance(node, ast.Call) and node.args:
            func = node.func
            if (isinstance(func, ast.Name) and func.id in loaders) or (
                isinstance(func, ast.Attribute) and func.attr in {"import_module", "__import__"}
            ):
                value = node.args[0]
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    yield value.value


def test_engine_imports_and_adapter_direction():
    for root in ("sag_api", "sag_agent", "scripts"):
        for path in (_API / root).rglob("*.py"):
            adapter = path.is_relative_to(_API / "sag_api" / "sag")
            package = ".".join(path.relative_to(_API).parent.parts)
            for module in _imports(path.read_text(encoding="utf-8-sig"), package):
                if adapter:
                    assert module.split(".")[:2] not in (["sag_api", "jobs"], ["sag_api", "services"]), (path, module)
                if module == "aimlab.sag" or module.startswith("aimlab.sag."):
                    assert adapter and module in _PUBLIC, (path, module)


def test_embedded_dsh_uses_the_same_public_engine_api():
    dsh = _API.parents[1] / "integrations" / "dsh-kg"
    for runtime in (dsh / "python", dsh / "packages" / "dsh-kg"):
        src = runtime / "runtime" / "src"
        assert (src / "dsh_kg_runtime" / "engines.py").is_file()
        for path in src.rglob("*.py"):
            package = ".".join(path.relative_to(src).parent.parts)
            for module in _imports(path.read_text(encoding="utf-8-sig"), package):
                if module == "aimlab.sag" or module.startswith("aimlab.sag."):
                    assert module in _PUBLIC, (path, module)


def test_module_aliases_obey_the_same_boundary():
    for source in (
        "import aimlab.sag as sdk\nsdk.core.adapters.defaults.OpenAILLMAdapter",
        "from aimlab import sag as sdk\nsdk.partitions.Article",
        "from aimlab.sag.partitions import Article",
        "from aimlab.sag.core.adapters import defaults",
        "manager._vector_store(source_id)",
        "manager.get_sag_session_factory(source_id)",
    ):
        with pytest.raises(AssertionError):
            list(_imports(source, "sag_api.sag"))
    source = "from importlib import import_module as load\nload('aimlab.sag.db')"
    assert "aimlab.sag.db" in _imports(source, "sag_api.sag")
    source = "import aimlab.sag as sdk\nimport json as load\nsdk.DataEngine\nload.loads('{}')"
    assert set(_imports(source, "sag_api.sag")) == {"aimlab.sag", "json"}
