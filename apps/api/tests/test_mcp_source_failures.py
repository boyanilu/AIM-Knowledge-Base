"""Use a real in-memory MCP session to check empty, unavailable and mixed sources."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from sag_api.mcp import server


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args", "helper", "empty", "miss", "hit"),
    [
        ("grep", {"pattern": "alpha"}, "grep_published_chunks", [], "未匹配",
         [{"heading": "alpha", "chunk_id": "c", "snippet": "evidence"}]),
        ("get_entity", {"name": "alpha"}, "find_entity_context", None, "未找到该实体",
         (SimpleNamespace(name="alpha", type="term"), ["evidence"])),
        ("get_chunk", {"chunk_id": "c"}, "get_published_chunk", None, "未找到该分块",
         SimpleNamespace(heading="alpha", content="evidence")),
    ],
)
async def test_mcp_source_failure_is_not_a_miss(monkeypatch, tool, args, helper, empty, miss, hit):
    sources = [SimpleNamespace(id=key, name=key, sag_source_config_id=key) for key in ("first", "second")]
    read = AsyncMock(return_value=empty)
    monkeypatch.setattr(server, helper, read)
    with server.use_scope(object(), sources):
        async with create_connected_server_and_client_session(server.build_source_mcp()) as client:
            await client.initialize()
            result = await client.call_tool(tool, args)
            assert not result.isError and miss in result.content[0].text

            read.side_effect = TimeoutError("internal details")
            result = await client.call_tool(tool, args)
            text = result.content[0].text
            assert result.isError and "超时" in text and "重试" in text
            assert miss not in text and "internal details" not in text

            read.side_effect = [TimeoutError(), hit]
            result = await client.call_tool(tool, args)
            text = result.content[0].text
            assert not result.isError and "不完整" in text and "重试" in text
            assert "first" in text and "second" in text and "evidence" in text

            read.side_effect = [empty, RuntimeError("internal details")]
            result = await client.call_tool(tool, args)
            text = result.content[0].text
            assert result.isError and "查询失败" in text and "重试" in text and miss not in text
            assert "internal details" not in text
