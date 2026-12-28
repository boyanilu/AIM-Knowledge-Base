"""Private model adapters for platform processing, queries and maintenance."""

from contextlib import aclosing

from aimlab.sag import EngineConfig, EngineRuntime
from aimlab.sag.core.adapters import AdapterRegistry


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
