"""自部署 MinerU 协议协商。只读探测，不用待解析的文件试错。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import weakref
from collections import OrderedDict
from typing import Any, Literal

import httpx

from sag_api.core.config import Settings
from sag_api.core.errors import ServiceUnavailableError, UpstreamError
from sag_api.parsing.mineru import PauseCallback, StateCallback
from sag_api.parsing.mineru_artifacts import MinerUResult
from sag_api.parsing.mineru_legacy import LegacyMinerUClient
from sag_api.parsing.mineru_v1 import SelfHostedMinerUClient, _ProtocolMismatch

Protocol = Literal["v1", "legacy"]
_CacheKey = tuple[str, bytes, bool]
_TTL = 300
_MAX_ENDPOINTS = 128
_METADATA_LIMIT = 2 * 1024 * 1024
_protocols: OrderedDict[_CacheKey, tuple[float, Protocol]] = OrderedDict()
_locks: weakref.WeakValueDictionary[_CacheKey, asyncio.Lock] = weakref.WeakValueDictionary()


class AutoMinerUClient(SelfHostedMinerUClient):
    """在选择文档缓存之前确定协议，同一次解析始终使用同一个客户端。"""

    def __init__(self, settings: Settings):
        super().__init__(settings)
        self._settings = settings.model_copy()
        self._key = (self._api_root, hashlib.sha256(self._api_key.encode()).digest(), self._allow_private)
        self._selected: SelfHostedMinerUClient | None = None
        self._signature = super().signature

    @property
    def signature(self) -> str:
        return self._signature

    async def identify(self) -> SelfHostedMinerUClient:
        async with _locks.setdefault(self._key, asyncio.Lock()):
            cached = _protocols.get(self._key)
            if cached and cached[0] > time.monotonic():
                protocol = cached[1]
                _protocols.move_to_end(self._key)
            else:
                protocol = await self._probe()
                _protocols[self._key] = (time.monotonic() + _TTL, protocol)
                _protocols.move_to_end(self._key)
                if len(_protocols) > _MAX_ENDPOINTS:
                    _protocols.popitem(last=False)
        client = LegacyMinerUClient if protocol == "legacy" else SelfHostedMinerUClient
        self._selected = client(self._settings)
        self._signature = self._selected.signature
        return self._selected

    async def _metadata(self, client: httpx.AsyncClient, path: str) -> dict[str, Any]:
        await self._check_base_host()
        async with client.stream("GET", f"{self._api_root}/{path}", headers=self._headers) as response:
            if response.status_code in {404, 405}:
                return {}
            if not response.is_success:
                self._raise_status(response.status_code, "MinerU 协议识别", "无法读取服务元数据")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > _METADATA_LIMIT:
                    raise UpstreamError("MinerU 协议识别响应超过允许大小")
                body.extend(chunk)
        try:
            payload = json.loads(body)
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    async def _probe(self) -> Protocol:
        try:
            async with httpx.AsyncClient(timeout=min(5.0, self._request_timeout)) as client:
                health = await self._metadata(client, "v1/health")
                if health.get("status") == "ok":
                    return "v1"
                health = await self._metadata(client, "health")
                if health.get("status") == "healthy" and (
                    health.get("version") == "3.4.5" or health.get("protocol_version") == 2
                ):
                    return "legacy"
                # 有的代理屏蔽健康检查，改用 OpenAPI 中实际公开的任务路由。
                paths = (await self._metadata(client, "openapi.json")).get("paths")
                if isinstance(paths, dict):
                    if _has_method(paths, "/v1/tasks", "post"):
                        return "v1"
                    if (
                        _has_method(paths, "/tasks", "post")
                        and _has_method(paths, "/tasks/{task_id}", "get")
                        and _has_method(paths, "/tasks/{task_id}/result", "get")
                    ):
                        return "legacy"
        except httpx.TimeoutException as exc:
            raise ServiceUnavailableError("MinerU 自部署服务协议识别超时") from exc
        except httpx.RequestError as exc:
            raise ServiceUnavailableError(f"无法连接 MinerU 自部署服务：{exc}") from exc
        raise UpstreamError("无法识别 MinerU 自部署任务接口，请检查 Base URL 和健康检查路由")

    async def parse_result(
        self,
        path: str,
        *,
        state: dict[str, Any] | None = None,
        on_state: StateCallback | None = None,
        should_pause: PauseCallback | None = None,
    ) -> MinerUResult:
        client = self._selected or await self.identify()
        self._selected = None
        current = dict(state or {})
        if current.get("signature", client.signature) != client.signature:
            current.clear()
        current["signature"] = client.signature
        try:
            return await client.parse_result(path, state=current, on_state=on_state, should_pause=should_pause)
        except _ProtocolMismatch:
            # 绝不在失败的提交后换协议重传文件。下一个请求重新探测。
            _protocols.pop(self._key, None)
            raise


def _has_method(paths: dict[str, Any], path: str, method: str) -> bool:
    route = paths.get(path)
    return isinstance(route, dict) and method in route
