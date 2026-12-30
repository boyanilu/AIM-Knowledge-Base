# AIM 知识库本机启动与排查

## 快速启动

在**仓库根目录**打开 PowerShell，任选一种启动方式。首次运行先[安装依赖](#首次安装依赖)。按 `Ctrl+C` 停止对应服务。

### 方式一 用 Node 统一启动

以飞机制造工艺版 `b` 为例。**在一个终端任选一条**，每条都会启动 API 和 Web。首次使用桌面端或 DSH，先按表中链接安装依赖。

| 要打开的界面 | 启动命令 |
| --- | --- |
| 知识库网页 | `node scripts/edition.mjs dev b` |
| 网页和 [DSH 智能体](../setup.md#dsh-插件) | `node scripts/edition.mjs dev b --dsh` |
| 网页和[桌面窗口](../setup.md#桌面窗口) | `node scripts/edition.mjs dev b --desktop` |
| 网页、桌面窗口和 DSH | `node scripts/edition.mjs dev b --desktop --dsh` |

打开 [http://localhost:4007](http://localhost:4007)。`--desktop` 会额外打开 Electron 桌面窗口。`--dsh` 会启动 DeepSeek Harness（DSH）网页智能体。

使用 DSH 时，先在知识库网页登录，再打开终端打印的 **DSH 本机登录链接**。只输入端口地址可能返回 `401`。完整链接含临时凭据，请勿转发。

启动[其他版本](#核对版本和数据目录)时，把 `b` 换成 `a` 或 `default`。不同版本可同时运行。更改选项前先停止该版。

### 方式二 旧版前后端分开启动

继续用 `apps/api/.data/` 中的开发库时选这种方式。`dev default` 使用独立库，两边的数据不会自动同步。

#### 终端 1 启动 API 后端

第一行仅在缺少 `apps/api/.env` 时复制示例配置，保留已有设置。

```powershell
if (-not (Test-Path apps/api/.env)) { Copy-Item apps/api/.env.example apps/api/.env }
uv --directory apps/api run --no-sync uvicorn sag_api.main:app --reload --host 127.0.0.1 --port 8000
```

打开[就绪检查](http://127.0.0.1:8000/api/v1/system/ready)，`status` 为 `ready` 即可使用。保持这个终端运行。

#### 终端 2 启动 Web 前端

```powershell
npm --prefix apps/web run dev
```

打开 [http://localhost:3000](http://localhost:3000)。只调试一端时，可单独运行对应命令。遇到冲突时可[更换端口](#端口被占用时)。

## 首次安装依赖

准备 Python 3.12、uv、Node.js 24 和 npm。需要 DSH 时建议使用 Node.js 24.22.3。

在新检出的目录中执行一次。已有的 `apps/api/.env` 会保留。依赖锁文件变更时，在对应目录重新同步依赖。

```powershell
uv --directory apps/api sync --frozen --extra dev --python 3.12
npm --prefix apps/web ci
```

安装完成后返回[快速启动](#快速启动)。完整配置见[版本启动指南](../setup.md)。

## 核对版本和数据目录

| 版本 ID | Web | API 端口 | 默认数据目录 |
| --- | --- | --- | --- |
| `a` | [火箭结构设计知识库](http://localhost:3963) | 8963 | `.data/editions/a/` |
| `b` | [飞机制造工艺知识库，含 PCD](http://localhost:4007) | 9007 | `.data/editions/b/` |
| `default` | [通用版独立实例](http://localhost:3348) | 8348 | `.data/editions/default/` |

首次启动会创建空库。按终端打印的地址打开页面，各版分别登录、配置模型。需要文件配置时，首次启动后在该版数据目录创建 `.env`，重启生效。版本运行密钥和连接文件由服务管理，不要跨版复制。详见[版本管理与旧库兼容说明](edition-implementation-plan.md)。

Node 启动的 Web 支持热更新，改动后端代码后需重启该版。旧版后端的 `--reload` 会自动重载代码。

## 检查 DSH 和个人 CLI

`node scripts/edition.mjs env b` 仅显示本版连接地址和路径。执行下表命令前，先在知识库 Web 登录，保持该版运行，另开终端。

首次使用前按 [DSH 插件](../setup.md#dsh-插件)或 [个人 CLI](../setup.md#命令行) 的说明安装依赖并构建。登录时把“开发用户”替换为该版 Web 中已有的用户名。

| 操作 | 命令 |
| --- | --- |
| 检查知识插件与 API 的连接 | `node scripts/edition.mjs dsh-kg b -- doctor` |
| 登录个人 CLI（本地模式） | `node scripts/edition.mjs aimkb b -- auth login --name "开发用户"` |
| 列出当前账号可见的信源 | `node scripts/edition.mjs aimkb b -- source list` |

`--` 左侧是启动器参数，右侧是工具命令。个人 CLI 需要单独登录。

## 启动本地 MinerU

需要本地解析 PDF 时，另开一个 PowerShell 窗口，确保能直接运行 `mineru-kit`。

```powershell
$env:MINERU_MODEL_SMALL_BACKEND = "torch"
$env:MINERU_MODEL_VLM_ENGINE = "llama-cpp"
mineru-kit api-server --host 127.0.0.1 --port 8001 --tier standard
```

启动后可查看[服务状态](http://127.0.0.1:8001/v1/health)。安装、模型下载和 API 接入见 [MinerU 部署指南](mineru-setup.md)。使用 Node 启动时，后端文件配置写入该版数据目录的 `.env`。

## 查看错误日志

打开 **设置 → 诊断 → 最近错误**，按日期、错误码或请求 ID 筛选。点击“刷新”读取最新记录。“导出诊断日志”包含全部已加载的记录、当前会话事件和可用的桌面运行日志，分享前请检查内容。

要排查一次问答，在回答下方或带有运行 ID 的错误详情里点击 **导出本轮问答诊断**，确认后下载 JSON。只有提问账号可以导出已保存的问题和回答。旧记录缺少关联信息，或其中一条消息已删除时，无法导出。

文件用 `run_id` 关联本轮问答、仍在保留期内的错误和当前浏览器会话中的相关事件。`request_id` 对应 HTTP 请求，`answer.reply_to_id` 指向原问题。文件包含问答原文、当时的模型和信源范围、联网开关、工具步骤、引用及附件元数据。提示词预览可能包含系统指令和历史对话片段，长上下文会截断。分享前请检查并移除敏感内容。

使用 Responses API 时，导出的 `stream_diagnostics` 按模型和事件类型汇总本轮遇到的未知流事件。可用 `run_id` 在后端日志中查找 `unknown_model_stream_event`。重复告警会限流，本轮计数会继续累加。每个后端进程最多保留 200 轮，自上次计数起保留 24 小时。重启、切换进程或记录过期后，该数组也可能为空。详见 [Responses API 诊断](responses-api.md#diagnosing-an-unfamiliar-stream-event)。

Node 启动的后端将日志写入该版数据目录的 `logs/errors.jsonl`，例如 `.data/editions/b/logs/errors.jsonl`。

旧版后端默认写入 `apps/api/.data/logs/errors.jsonl`，每个文件 512 KiB，保留一份轮转备份。修改 `SAG_DATA_DIR` 后，日志目录与引擎数据目录同级。页面最多读取当前账号和共享后台任务的最近 200 条错误，未登录请求的错误仅保存在服务端文件里。错误历史不保存问答正文，正常问答不会写入错误历史。

浏览器上报失败时，按账号在本机保留最近 50 条错误。无法识别账号时不写入本地存储。没有请求 ID 的同类网络错误或超时，若相邻两次间隔小于 30 秒，会合并显示次数和最后发生时间。

## 端口被占用时

### Node 统一启动

`--api-port` 和 `--web-port` 分别指定 API 和 Web 端口。加了 `--dsh` 时还可用 `--dsh-port` 指定 DSH 端口。各端口不能重复。

```powershell
node scripts/edition.mjs dev b --api-port 18000 --web-port 3101
```

此时打开 [http://localhost:3101](http://localhost:3101)。`--data-home <目录>` 指定多个版本的公共父目录，启动器自动追加版本 ID。重启及调用工具时沿用相同的 `--api-port`、`--web-port` 和 `--data-home`。详见[启动器选项](../setup.md#node-启动器命令和选项)。

### 旧版前后端和 MinerU

如果 3000 端口已占用，改用 [http://127.0.0.1:3200](http://127.0.0.1:3200)。

```powershell
npm --prefix apps/web run dev -- --hostname 127.0.0.1 --port 3200
```

把启动命令中的 `--port` 换成空闲端口，访问和检查地址也用新端口。根目录 `.env` 中的 `WEB_PORT` 和 `API_PORT` 用于 Docker Compose，对上面的命令无效。

| 服务与示例 | 同步修改的配置 | 重启 |
| --- | --- | --- |
| Web `3000 → 3200` | `SAG_ENVIRONMENT=dev` 时，本机用 `localhost` 或 `127.0.0.1` 访问无需改配置。其他环境在 `apps/api/.env` 中追加实际前端地址，例如 `SAG_CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3200`。 | Web，改过 `.env` 时也重启 API |
| API `8000 → 18000` | 在 `apps/web/.env.local`（没有就新建）中设置 `NEXT_PUBLIC_API_BASE=http://127.0.0.1:18000`，不加 `/api/v1`。 | API 和 Web |
| MinerU `8001 → 18001` | 在 `apps/api/.env` 中设置 `SAG_MINERU_BASE_URL=http://127.0.0.1:18001`。若在 Web 设置页保存过自托管地址，也要在那里更新，页面配置优先。 | MinerU 和 API |

仅在需要局域网访问时把后端改为 `--host 0.0.0.0`，前端用 `npm --prefix apps/web run dev`。

**从局域网访问 Web 时**，若 API 换了端口，`NEXT_PUBLIC_API_BASE` 要用服务器的实际地址，如 `http://192.168.1.10:18000`。留空或填写 `localhost`、`127.0.0.1` 时，前端会回退到服务器的 `8000` 端口。

<details>
<summary>旧版 API 改端口后，检查 DSH 和其他客户端的连接配置</summary>

- 在 Windows 上，API 启动时会为个人版 CLI 和 DSH 插件生成同一份 `%APPDATA%\AIM-KB\connection.json`。文件含插件访问令牌，请勿分享。若自定义路径，请为三个进程设置相同的 `SAG_DSH_CONNECTION_FILE` 绝对路径，插件专用的 `KG_DSH_CONNECTION_FILE` 会优先于它。
- 若 API 改用 `18000`，设置 `SAG_DSH_PUBLIC_URL=http://127.0.0.1:18000`，重启 API 后连接文件会自动刷新。
- 若 `SAG_CLIENT_PUBLIC_URL` 或 `SAG_CLIENT_WEB_URL` 指向旧端口，分别更新为新的 API 或 Web 地址，再重启 API。

</details>
