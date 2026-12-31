"""Private model adapters for platform processing, queries and maintenance."""

from contextlib import aclosing
from pathlib import Path

from aimlab.sag import EngineConfig, EngineRuntime
from aimlab.sag.core.adapters import AdapterRegistry
from sqlalchemy.engine import Connection


def check_workspace_schema(connection: Connection, root: Path) -> None:
    """Reuse the engine contract while the startup probe holds its read snapshot."""
    from aimlab.sag.storage import inspect_existing_relations, sqlite_has_content

    result = inspect_existing_relations(connection, storage_mode="normal")
    if result.schema_diffs:
        raise ValueError(result.schema_diffs[0])
    # SQLite can provision missing auxiliary tables when it opens an empty workspace.
    if result.missing_tables and sqlite_has_content(root):
        raise ValueError(f"Missing engine tables: {', '.join(result.missing_tables)}")


def build_adapters() -> AdapterRegistry:
    from sag_api.sag.query_adapters import install_query_adapters

    adapters = AdapterRegistry()
    install_query_adapters(adapters)
    return adapters


async def initialize_workspace(config: EngineConfig) -> None:
    """Create a fresh local workspace with the same adapters as normal startup."""
    # Register cleanup before start. An interrupted start may already hold a
    # lease, and the runtime cannot finish closing until the handle releases it.
    async with (
        aclosing(EngineRuntime(config, adapters=build_adapters())) as runtime,
        aclosing(runtime.bind(health_check=False)) as engine,
    ):
        await engine.start()
