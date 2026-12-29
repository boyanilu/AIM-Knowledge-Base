# 自托管 MinerU 部署与使用

选择「自托管 MinerU」并填写服务地址后，SAG 会自动识别任务接口。第 1 至 4 节以 MinerU 4.5.6 为例。已有 4.2.3、4.4.6 或 3.4.5 服务时，可直接从[第 5 节](#5-接入知识库后端)开始。

## 1. 安装与下载模型

在独立的 MinerU 目录使用 `uv` 创建 Python 3.12 环境。
~~~powershell
uv venv --python 3.12 .venv
uv pip install --python .\.venv\Scripts\python.exe --torch-backend=auto "mineru[torch]==4.5.6"
~~~

下载并校验标准解析（`standard`）所需的 `MinerU-4.5_models_torch` 和 `MinerU2.5-Pro-2605-1.2B-GGUF`。

~~~powershell
.\.venv\Scripts\mineru-kit.exe models download --tier standard --small-backend torch --vlm-engine llama-cpp --source auto
.\.venv\Scripts\mineru-kit.exe models verify --tier standard --small-backend torch --vlm-engine llama-cpp
~~~

如果自动下载源访问失败，可将 `--source auto` 改为 `--source modelscope` 后重试。

### 从 4.2.3 或 4.4.6 升级

1. 等待在途任务完成，停止使用原环境的 MinerU 服务。在原虚拟环境中执行上面的 `uv pip install` 命令。4.5 起 WebUI 单独打包，需要保留时将安装参数改为 `"mineru[torch,webui]==4.5.6"`。
2. **重新执行模型下载和校验命令**。4.5 的小模型使用新目录，旧的 `MinerU-4_models_torch` 可以保留。离线部署请在断网前完成这一步。详见 [MinerU 官方升级说明](https://opendatalab.github.io/MinerU/reference/changelog/#upgrading-from-44)。
3. 按第 4 节重启服务。地址、端口、密钥和档位保持不变时，SAG 的 `self_hosted` 配置无需调整。`SAG_MINERU_VERSION` 仅用于 302 服务。

- 4.5 起，PDF 插图和公式截图默认使用 WebP。知识库可以同时读取新版的 WebP 和旧版的 JPEG、PNG。遇到行内插图时，在「解析内容」中点击 `[IMG-1]` 等标号可跳到对应的图注。
- 4.4 起默认对超长页面自适应分页。SAG 读取结果包中的 `pagination/plan.json`，将标题索引 `headings.json` 的页码映射回原 PDF。原始结构化数据和图片名沿用解析页码。附带的 `pagination/source.pdf` 会增加下载大小，SAG 不另存这份 PDF。
- 升级服务不会自动刷新已缓存的解析结果。验证新版本时请用未解析过的 PDF。
- 4.4.6 已移除 `MINERU_PDF_MAX_UPSCALE_DPI` 和 `DOCVORTEX_PDF_MAX_UPSCALE_DPI`。如曾在 MinerU 服务环境中设置，请删除这两个变量。详见 [MinerU 更新记录](https://opendatalab.github.io/MinerU/reference/changelog/)。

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

## 5. 接入知识库后端

### Windows 桌面版

按 `Ctrl+Shift+W` 打开工作区连接，在「本机 MinerU 访问权限」中填写上一步的服务端口（默认 `8001`），确认端口由自己启动的服务使用后，点击「允许此端口」。回到本机知识库的文档解析设置，选择「自托管 MinerU」，填写 `http://127.0.0.1:8001`。如果服务使用了密钥，在这里填写同一密钥。

这项授权只适用于本机工作区的一个回环地址和端口（1024–65535）。更换端口会替换原授权，点击「撤销授权」会取消后续访问。管理员另行配置的私网访问规则保持生效。远程工作区需要在相应服务器上配置 MinerU。

### 宿主机直接运行 SAG

如果 SAG API 与 MinerU 都在同一宿主机直接运行，编辑 `apps/api/.env`。首次配置时可从 `apps/api/.env.example` 创建该文件，保存后重启后端。

```dotenv
SAG_DOCUMENT_PARSER=mineru
SAG_MINERU_PROVIDER=self_hosted
SAG_MINERU_BASE_URL=http://127.0.0.1:8001
SAG_MINERU_ALLOW_PRIVATE_BASE_URL=true
# 仅 V1 Tasks API 支持指定解析档位（flash/basic/standard/advanced），留空使用服务端默认
# SAG_MINERU_TIER=
# 可选：若启动 api-server 时配置了 --api-key，则在此填入同一 Key
# SAG_MINERU_API_KEY=
```

也可以保留 `SAG_DOCUMENT_PARSER=auto`，配置好 MinerU 后，PDF 会优先使用该服务。上面的启动命令允许匿名访问，`SAG_MINERU_API_KEY` 可留空。如果后端使用 HTTP 代理，将 `127.0.0.1` 和 `localhost` 加入后端进程的 `NO_PROXY` 环境变量。

在 Web 设置页的文档解析配置中，也可以选择「自托管 MinerU」，填写服务地址并按需输入密钥。切换到或离开自托管服务，或更改自托管地址时，旧密钥不会带到新地址。私网访问权限和解析档位仍由后端环境变量控制。使用 V1 Tasks API 时，档位留空会让服务端依次从 `standard`、`basic`、`flash`、`advanced` 中选择首个可用档位。

### 接入已有的 MinerU 3.4.5 服务

已有 `mineru-api` 服务时，填写服务根地址，端口按实际部署修改。下面以本机的 8010 端口为例。

```dotenv
SAG_DOCUMENT_PARSER=mineru
SAG_MINERU_PROVIDER=self_hosted
SAG_MINERU_BASE_URL=http://127.0.0.1:8010
SAG_MINERU_ALLOW_PRIVATE_BASE_URL=true
```

SAG 向 3.4.5 提交任务时使用 `backend=pipeline` 和 `lang_list=ch`，忽略 `SAG_MINERU_TIER`。两种协议的任务状态和解析结果缓存相互独立，切换协议后不会沿用另一种协议的任务 ID 或解析结果。

### 自动识别任务接口

SAG 先请求 `GET /v1/health`，未识别出 V1 时再请求 `GET /health`，必要时通过 `GET /openapi.json` 确认可用的任务接口。识别成功后，后端会将协议缓存 5 分钟。

如果更换了同一地址上的 MinerU 服务，原协议的任务创建接口已不存在，SAG 会清除协议缓存，在下次解析时重新识别。超时或鉴权失败不会触发协议切换。此时请检查服务是否可达、代理配置和密钥。

### Docker Desktop 运行 SAG

如果 SAG API 在容器内、MinerU 在宿主机上，参照仓库根目录的 `.env.example`，将上述 SAG 配置写入根目录 `.env`，并作以下调整：

- 把 MinerU 启动命令中的监听地址改为 `--host 0.0.0.0`（或宿主机局域网 IP）。
- 将 `SAG_MINERU_BASE_URL` 改为宿主机地址，端口与 MinerU 服务一致。上述 4.x 示例使用 `http://host.docker.internal:8001`，3.4.5 示例使用 `http://host.docker.internal:8010`。保持 `SAG_MINERU_ALLOW_PRIVATE_BASE_URL=true`。容器内的 `127.0.0.1` 指向容器自身，不能用于访问宿主机服务。
- Compose 默认等待 MinerU 任务完成的时间为 2 小时。可在根目录 `.env` 用 `SAG_MINERU_POLL_TIMEOUT` 调整秒数，默认值为 `7200`。
- 如需为 API 容器启用出站代理，在根目录 `.env` 设置 `SAG_HTTP_PROXY` 和 `SAG_HTTPS_PROXY`。Compose 会将它们映射到容器的代理环境变量。`SAG_NO_PROXY` 默认包含 `localhost,127.0.0.1,host.docker.internal`。若使用局域网地址访问 MinerU，请把对应主机或 IP 也加入此列表。
- 在共享网络上为服务配置鉴权。4.5.6 和 4.4.6 可通过 `--api-key` 设置密钥，3.4.5 可在反向代理上配置 Bearer 鉴权。将 `SAG_MINERU_API_KEY` 设为相同的值。

在仓库根目录执行 `docker compose up -d --force-recreate api`，使部署配置生效。Linux Docker 如未默认解析 `host.docker.internal`，需在 Compose 中为 API 服务添加 `extra_hosts: ["host.docker.internal:host-gateway"]`。

## 6. 验证与故障排查

### 验证 MinerU 服务

在另一个 PowerShell 窗口中，按服务版本运行对应的检查命令。

```powershell
# MinerU 4.5.6、4.4.6、4.2.3
curl.exe --noproxy "*" http://127.0.0.1:8001/v1/health

# MinerU 3.4.5
curl.exe --noproxy "*" http://127.0.0.1:8010/health
```

上述 4.x 服务的响应应包含 `"status":"ok"`，可核对 `version` 确认升级生效。3.4.5 的响应应包含 `"status":"healthy"`、`"version":"3.4.5"` 和 `"protocol_version":2`。若改用其他端口，验证命令也要使用该端口。

### Windows 报 WinError 10013

如果启动服务时出现“以一种访问权限不允许的方式做了一个访问套接字的尝试”，运行 `netsh interface ipv4 show excludedportrange protocol=tcp` 检查监听端口是否位于 Windows 的 TCP 排除范围内。若是，改用确认可绑定的空闲端口（例如 `18001`），同时修改启动命令的 `--port` 和 `SAG_MINERU_BASE_URL`；Docker Desktop 接入时使用 `http://host.docker.internal:<新端口>`。其他 SAG 配置无需调整。

### 验证 SAG 解析结果

向 SAG 上传一份新的 PDF。解析结束后，登录并查询 `GET /api/v1/sources/{source_id}/documents/{document_id}`。本地 MinerU 解析成功时，文档详情会显示 `parser_provider=mineru`、`mineru_provider=self_hosted` 和 `parser_status=done`。如果出现 `fallback_from=mineru`，可查看 `fallback_reason` 确定回退原因。

### 配置未生效

此前在应用设置页保存的解析器和 MinerU 配置优先于环境变量。通过鉴权的 `GET /api/v1/system/model-config` 查看生效值，并使用同一路径的 `PUT` 更新已保存的配置。导入 PDF 前先核对实际生效配置。

