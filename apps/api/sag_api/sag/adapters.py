"""Private model adapters for platform processing, queries and maintenance."""

from aimlab.sag import EngineConfig, EngineRuntime
from aimlab.sag.core.adapters import AdapterRegistry


def build_adapters() -> AdapterRegistry:
    from sag_api.sag.query_adapters import install_query_adapters

    adapters = AdapterRegistry()
    install_query_adapters(adapters)
    return adapters


async def initialize_workspace(config: EngineConfig) -> None:
    """Create a fresh local workspace with the same adapters as normal startup."""
    runtime = EngineRuntime(config, adapters=build_adapters())
    try:
        async with runtime.bind(health_check=False):
            pass
    finally:
        await runtime.aclose()
