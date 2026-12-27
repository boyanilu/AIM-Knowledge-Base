"""Ratchet the API's engine dependencies and prohibit adapter-to-service cycles."""

import ast
from collections import defaultdict
from importlib.util import resolve_name
from pathlib import Path

_API = Path(__file__).resolve().parents[1]
_PUBLIC = {"", "config", "exceptions", "operations", "pipeline", "multimodal", "core.adapters"}

# Each entry is a specific consumer of an internal module. A removed dependency
# must also disappear here, so it cannot slip back in on the next upgrade.
_INTERNAL = {
    "core.adapters.defaults": {"embedding_probe", "query_adapters"},
    "core.ai.embedding": {"query_adapters"},
    "core.ai.jev": {"jev_probe"},
    "core.ai.structured": {"config_builder", "generation/llm"},
    "core.prompt.manager": {"document_identity"},
    "core.resources": {"source_version", "vector_reset"},
    "core.storage.index_schemas": {"lancedb_delete", "vector_generation"},
    "core.storage.lancedb_store": {"vector_schema"},
    "core.storage.repositories.bundle": {"source_version", "vector_reset"},
    "core.storage.runtime": {"vector_generation"},
    "core.storage.schema": {"vector_reset"},
    "db": {"document_identity", "engine_manager", "event_embeddings"},
    "db.models": {
        "content_reader", "engine_manager", "octx_importer", "octx_smoke_test", "octx_snapshot",
        "octx_vector_rebuilder", "partition", "source_version", "universe_reader", "vector_reset", "visibility",
    },
    "modules.extract.config": {"event_embeddings", "octx_vector_rebuilder"},
    "modules.extract.prompts": {"document_identity"},
    "modules.extract.saver": {"event_embeddings", "source_version", "vector_reset"},
    "modules.extract.schema": {"document_identity"},
    "modules.load.chunking": {"markdown_images"},
    "multimodal.embedding": {"image_vectors"},
    "multimodal.fingerprints": {"image_candidates", "image_vector_compatibility", "image_vectors"},
    "multimodal.lance": {"image_index_store"},
    "multimodal.postgres": {"image_index_store"},
    "utils.batch": {"event_embeddings"},
}


def _imports(path):
    package = ".".join(path.relative_to(_API).parent.parts)
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
        if isinstance(node, ast.ImportFrom):
            name = resolve_name("." * node.level + (node.module or ""), package)
            if name in {"sag_api", "aimlab"}:
                yield from (name + "." + item.name for item in node.names)
            else:
                yield name
        elif isinstance(node, ast.Import):
            yield from (item.name for item in node.names)
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            if getattr(func, "attr", getattr(func, "id", "")) in {"import_module", "__import__"}:
                value = node.args[0]
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    yield value.value


def test_engine_imports_and_adapter_direction():
    internal = defaultdict(set)
    for root in ("sag_api", "sag_agent"):
        for path in (_API / root).rglob("*.py"):
            relative = path.relative_to(_API).with_suffix("").as_posix()
            adapter = relative.startswith("sag_api/sag/")
            for module in _imports(path):
                if adapter:
                    assert module.split(".")[:2] not in (["sag_api", "jobs"], ["sag_api", "services"]), (path, module)
                if module.startswith("aimlab.sag."):
                    name = module.removeprefix("aimlab.sag.")
                    if name not in _PUBLIC:
                        consumer = relative.removeprefix("sag_api/").removeprefix("sag/")
                        internal[name].add(consumer)
    assert dict(internal) == _INTERNAL
