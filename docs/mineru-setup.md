# MinerU 4.2.3 部署与使用

## 1. 安装与下载模型

在独立的 MinerU 目录使用 `uv` 创建 Python 3.12 环境。
~~~powershell
uv venv --python 3.12 .venv
uv pip install --python .\.venv\Scripts\python.exe --torch-backend=auto "mineru[torch]==4.2.3"
~~~

下载并校验 **Standard** 所需的两套权重。命令会一起准备 `MinerU-4_models_torch` 和 `MinerU2.5-Pro-2605-1.2B-GGUF`。

~~~powershell
.\.venv\Scripts\mineru-kit.exe models download --tier standard --small-backend torch --vlm-engine llama-cpp --source auto
.\.venv\Scripts\mineru-kit.exe models verify --tier standard --small-backend torch --vlm-engine llama-cpp
~~~

如果自动下载源访问失败，可将 `--source auto` 改为 `--source modelscope` 后重试。

## 2. 选择解析档位

| 档位 | 处理方式 | 适用场景 |
| --- | --- | --- |
| 极速解析（`flash`） | 以原生提取为主，优先使用 PDF 文字层 | 快速预览、结构简单且可选中文字的 PDF |
| 基础解析（`basic`） | 用传统小模型做版面、OCR、公式和表格解析 | 资源有限、版面较简单的 PDF 或扫描件 |
| 标准解析（`standard`） | 小模型做版面检测，视觉语言模型处理需要识别的文字、公式和表格 | 日常 PDF、扫描件以及含公式和表格的资料 |
| 高级解析（`advanced`） | 让视觉语言模型参与更多步骤，包括版面分析 | Standard 处理困难的页面，需要时再对比试跑 |


## 3. 使用命令行转换

在执行解析或启动服务的 PowerShell 中设置后端。新开终端时，重新执行这两行。

~~~powershell
$env:MINERU_MODEL_SMALL_BACKEND = "torch"
$env:MINERU_MODEL_VLM_ENGINE = "llama-cpp"
~~~

将下面的输入文件名换成实际路径。
~~~powershell
# 转换全文，打包 Markdown、结构化 JSON 和图片
.\.venv\Scripts\mineru-kit.exe parse ".\test.pdf" --tier standard --format zip -o ".\test.zip"
~~~

## 4. 启动 MinerU 服务

在已设置第 3 节后端变量的 PowerShell 终端运行：

```powershell
.\.venv\Scripts\mineru-kit.exe api-server --host 127.0.0.1 --port 8001 --tier standard
```

这条命令启动 MinerU HTTP 服务，支持 `flash`、`basic` 和 `standard`。需要开放 `advanced` 时，将 `--tier standard` 改为 `--tier advanced`。

## 5. 接入 SAG 后端

### 宿主机直接运行 SAG

如果 SAG API 与 MinerU 都在同一宿主机直接运行，编辑 `apps/api/.env`。首次配置时可从 `apps/api/.env.example` 创建该文件，保存后重启后端。

```dotenv
SAG_DOCUMENT_PARSER=mineru
SAG_MINERU_PROVIDER=self_hosted
SAG_MINERU_BASE_URL=http://127.0.0.1:8001
SAG_MINERU_ALLOW_PRIVATE_BASE_URL=true
# 可选：指定解析档位（flash/basic/standard/advanced），留空使用服务端默认
# SAG_MINERU_TIER=
# 可选：若启动 api-server 时配置了 --api-key，则在此填入同一 Key
# SAG_MINERU_API_KEY=
```

也可以保留 `SAG_DOCUMENT_PARSER=auto`，配置好 MinerU 后，PDF 会优先使用该服务。上面的启动命令允许匿名访问，`SAG_MINERU_API_KEY` 可留空。如果后端使用 HTTP 代理，将 `127.0.0.1` 和 `localhost` 加入后端进程的 `NO_PROXY` 环境变量。

### Docker Desktop 运行 SAG

如果 SAG API 在容器内、MinerU 在宿主机上，参照仓库根目录的 `.env.example`，将上述 SAG 配置写入根目录 `.env`，并作以下调整：

- 把 MinerU 启动命令中的监听地址改为 `--host 0.0.0.0`（或宿主机局域网 IP）。
- 将 `SAG_MINERU_BASE_URL` 改为 `http://host.docker.internal:8001`（或宿主机局域网地址），保持 `SAG_MINERU_ALLOW_PRIVATE_BASE_URL=true`。容器内的 `127.0.0.1` 指向容器自身，不能用于访问宿主机服务。
- Compose 默认等待 MinerU 任务完成的时间为 2 小时。可在根目录 `.env` 用 `SAG_MINERU_POLL_TIMEOUT` 调整秒数，默认值为 `7200`。
- 如需为 API 容器启用出站代理，在根目录 `.env` 设置 `SAG_HTTP_PROXY` 和 `SAG_HTTPS_PROXY`。Compose 会将它们映射到容器的代理环境变量。`SAG_NO_PROXY` 默认包含 `localhost,127.0.0.1,host.docker.internal`。若使用局域网地址访问 MinerU，请把对应主机或 IP 也加入此列表。
- 在共享网络上，启动 MinerU 时用 `--api-key` 指定密钥，并将 `SAG_MINERU_API_KEY` 设为相同的值。

在仓库根目录执行 `docker compose up -d --force-recreate api`，使部署配置生效。Linux Docker 如未默认解析 `host.docker.internal`，需在 Compose 中为 API 服务添加 `extra_hosts: ["host.docker.internal:host-gateway"]`。

## 6. 验证与故障排查

### 验证 MinerU 服务

在另一个 PowerShell 窗口运行：

```powershell
curl.exe --noproxy "*" http://127.0.0.1:8001/v1/health
```

响应应包含 `"status":"ok"`。

### 验证 SAG 解析结果

向 SAG 上传一份新的 PDF。解析结束后，登录并查询 `GET /api/v1/sources/{source_id}/documents/{document_id}`。本地 MinerU 解析成功时，文档详情会显示 `parser_provider=mineru`、`mineru_provider=self_hosted` 和 `parser_status=done`。如果出现 `fallback_from=mineru`，可查看 `fallback_reason` 确定回退原因。

### 配置未生效

此前在应用设置页保存的解析器和 MinerU 配置优先于环境变量。通过鉴权的 `GET /api/v1/system/model-config` 查看生效值，并使用同一路径的 `PUT` 更新已保存的配置。导入 PDF 前先核对实际生效配置。

