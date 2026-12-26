"""自部署 MinerU 3.4.5：一次 multipart 上传，按任务 ID 轮询并下载 ZIP。"""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any

from sag_api.core.errors import ServiceUnavailableError, UpstreamError
from sag_api.core.paths import long_path
from sag_api.parsing.mineru import ParsePaused, PauseCallback, StateCallback, _find_error_message
from sag_api.parsing.mineru_artifacts import MinerUResult
from sag_api.parsing.mineru_v1 import SelfHostedMinerUClient, _mineru_file_name, _required_string


class LegacyMinerUClient(SelfHostedMinerUClient):
    @property
    def signature(self) -> str:
        return f"mineru-legacy-{self._parse_method}"

    async def _submit_pdf(self, path: str) -> dict[str, Any]:
        # 3.x 默认使用 hybrid-engine。显式选择支持 auto/txt/ocr 的本地 pipeline，
        # 不传 V1 的 tier。使用文件句柄让 HTTPX 分块发送 PDF。
        options = {
            "backend": "pipeline",
            "lang_list": "ch",
            "parse_method": self._parse_method,
            "response_format_zip": "true",
            "return_md": "true",
            "return_images": "true",
            "return_middle_json": "true",
            "return_content_list": "true",
        }
        try:
            with long_path(path).open("rb") as source:
                if not os.fstat(source.fileno()).st_size:
                    raise UpstreamError("待解析文件为空")
                return await self._task_json(
                    "POST",
                    "tasks",
                    "提交解析任务",
                    data=options,
                    files={"files": (_mineru_file_name(path), source, "application/pdf")},
                )
        except OSError as exc:
            raise UpstreamError(f"无法读取待解析文件：{exc}") from exc

    async def _run(
        self,
        path: str,
        current: dict[str, Any],
        *,
        on_state: StateCallback | None,
        should_pause: PauseCallback | None,
    ) -> MinerUResult:
        if not current.get("task_id"):
            if should_pause is not None and await should_pause():
                raise ParsePaused()
            if on_state:
                await on_state({**current, "status": "uploading"})
            receipt = await self._submit_pdf(path)
            current["task_id"] = _required_string(receipt, "task_id", "提交解析任务")
            current["status"] = "pending"
            if on_state:
                await on_state(dict(current))

        # 即使服务在反向代理后返回了其他主机的 status_url/result_url，
        # 也只从配置的同源路径读取任务，保留代理前缀。
        task_id = _required_string(current, "task_id", "查询解析任务")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
            raise UpstreamError("MinerU 任务 ID 无效")
        task_path = f"tasks/{task_id}"
        deadline = time.monotonic() + self._poll_timeout
        while True:
            if should_pause is not None and await should_pause():
                raise ParsePaused()
            payload = await self._task_json("GET", task_path, "查询解析任务", lost_on_404=True)
            if payload.get("task_id", task_id) != task_id:
                raise UpstreamError("MinerU 返回的任务 ID 与请求不符")
            status = payload.get("status")
            if status == "completed":
                return await self._download_zip(f"{task_path}/result")
            if status == "failed":
                raise UpstreamError(f"MinerU 解析失败：{_find_error_message(payload) or '未知错误'}")
            if status not in ("pending", "processing"):
                raise UpstreamError(f"MinerU 返回未知任务状态：{status or '空'}")
            progress = "running" if status == "processing" else "pending"
            if progress != current.get("status"):
                current["status"] = progress
                if on_state:
                    await on_state(dict(current))
            if time.monotonic() >= deadline:
                raise ServiceUnavailableError(f"MinerU 解析等待超时（任务 {task_id}）")
            await asyncio.sleep(self._poll_interval)
