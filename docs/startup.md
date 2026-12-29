# 本地启动命令速查

以下命令都在**仓库根目录**执行。按 `Ctrl+C` 停止对应服务。

<details>
<summary>首次运行时安装依赖（Python 3.12、uv、Node.js 24 和 npm）</summary>

在新检出的目录中执行一次。已有的 `apps/api/.env` 会保留。依赖锁文件变更时，在对应目录重新同步依赖。

```powershell
if (-not (Test-Path apps/api/.env)) { Copy-Item apps/api/.env.example apps/api/.env }
uv --directory apps/api sync --frozen --extra dev --python 3.12
npm --prefix apps/web ci
```

</details>

## 选择甲方版本

首次配置、桌面窗口、DSH 与个人 CLI 的完整步骤见[版本启动指南](../setup.md)。

安装依赖后，每个版本只需一个终端。需要同时对照时，在两个终端各执行一行。

```powershell
node scripts/edition.mjs dev a
node scripts/edition.mjs dev b
```

| 选择 | Web | API | 数据位置 |
| --- | --- | --- | --- |
| `a` | [火箭结构设计知识库](http://localhost:3963) | 8963 | `.data/editions/a/` |
| `b` | [飞机制造工艺知识库，含 PCD](http://localhost:4007) | 9007 | `.data/editions/b/` |
| `default` | [通用版独立实例](http://localhost:3348) | 8348 | `.data/editions/default/` |

首次启动会创建空库。按终端打印的地址打开页面，各版分别登录、配置模型。需要文件配置时，首次启动后在该版数据目录创建 `.env`，重启生效。版本运行密钥和连接文件由服务管理，不要跨版复制。普通开发入口仍使用原有配置和知识库，见下方 API、Web 命令。

端口冲突时可指定 `--api-port 8101 --web-port 3101`。`--data-home <目录>` 指定多个版本的公共父目录，启动器自动追加版本 ID。重启及调用工具时使用同一组参数。改后端代码后重启该版，Web 页面支持热更新。

```powershell
node scripts/edition.mjs env a
node scripts/edition.mjs dsh-kg a -- doctor
node scripts/edition.mjs aimkb a -- auth login --name "开发用户"
node scripts/edition.mjs aimkb a -- source list
```

`env` 仅显示本版连接地址和路径。后面三条命令使用本地构建的工具，首次使用前按 [DSH 插件](../integrations/dsh-kg/README.md)或 [个人 CLI](../integrations/aimkb-cli/README.en.md) 的说明安装依赖并构建。登录时把“开发用户”替换为该版 Web 中已有的用户名。详情见[多甲方实施计划及旧库兼容说明](edition-implementation-plan.md)。

## API 后端（8000）

```powershell
uv --directory apps/api run --no-sync uvicorn sag_api.main:app --reload --host 0.0.0.0 --port 8000
```

打开[就绪检查](http://127.0.0.1:8000/api/v1/system/ready)，`status` 为 `ready` 即可使用。仅限本机访问时，将 `0.0.0.0` 换成 `127.0.0.1`。

## Web 前端（任选一个端口）

默认使用 [http://localhost:3000](http://localhost:3000)。

```powershell
npm --prefix apps/web run dev
```

如果 3000 端口已占用，改用 [http://127.0.0.1:3200](http://127.0.0.1:3200)。

```powershell
npm --prefix apps/web run dev -- --hostname 127.0.0.1 --port 3200
```

## MinerU（可选，8001）

需要本地解析 PDF 时，另开一个 PowerShell 窗口，确保能直接运行 `mineru-kit`。

```powershell
$env:MINERU_MODEL_SMALL_BACKEND = "torch"
$env:MINERU_MODEL_VLM_ENGINE = "llama-cpp"
mineru-kit api-server --host 127.0.0.1 --port 8001 --tier standard
```

启动后可查看[服务状态](http://127.0.0.1:8001/v1/health)。安装、模型下载和 API 接入见 [MinerU 部署指南](mineru-setup.md)。

## 查看错误日志

打开 **设置 → 诊断 → 最近错误**，按日期、错误码或请求 ID 筛选。点击“刷新”读取最新记录。“导出诊断日志”包含全部已加载的记录、当前会话事件和可用的桌面运行日志，分享前请检查内容。

要排查一次问答，在回答下方或带有运行 ID 的错误详情里点击 **导出本轮问答诊断**，确认后下载 JSON。只有提问账号可以导出已保存的问题和回答。旧记录缺少关联信息，或其中一条消息已删除时，无法导出。

文件用 `run_id` 关联本轮问答、仍在保留期内的错误和当前浏览器会话中的相关事件。`request_id` 对应 HTTP 请求，`answer.reply_to_id` 指向原问题。文件包含问答原文、当时的模型和信源范围、联网开关、工具步骤、引用及附件元数据。提示词预览可能包含系统指令和历史对话片段，长上下文会截断。分享前请检查并移除敏感内容。

使用 Responses API 时，导出的 `stream_diagnostics` 按模型和事件类型汇总本轮遇到的未知流事件。可用 `run_id` 在后端日志中查找 `unknown_model_stream_event`。重复告警会限流，本轮计数会继续累加。每个后端进程最多保留 200 轮，自上次计数起保留 24 小时。重启、切换进程或记录过期后，该数组也可能为空。详见 [Responses API 诊断](responses-api.md#diagnosing-an-unfamiliar-stream-event)。

后端默认写入 `apps/api/.data/logs/errors.jsonl`，每个文件 512 KiB，保留一份轮转备份。修改 `SAG_DATA_DIR` 后，日志目录与引擎数据目录同级。页面最多读取当前账号和共享后台任务的最近 200 条错误，未登录请求的错误仅保存在服务端文件里。错误历史不保存问答正文，正常问答不会写入错误历史。

浏览器上报失败时，按账号在本机保留最近 50 条错误。无法识别账号时不写入本地存储。没有请求 ID 的同类网络错误或超时，若相邻两次间隔小于 30 秒，会合并显示次数和最后发生时间。

## 端口被占用时

把启动命令中的 `--port` 换成空闲端口，访问和检查地址也用新端口。根目录 `.env` 中的 `WEB_PORT` 和 `API_PORT` 用于 Docker Compose，对上面的命令无效。

| 服务与示例 | 同步修改的配置 | 重启 |
| --- | --- | --- |
| Web `3000 → 3200` | `SAG_ENVIRONMENT=dev` 时，本机用 `localhost` 或 `127.0.0.1` 访问无需改配置。其他环境在 `apps/api/.env` 中追加实际前端地址，例如 `SAG_CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3200`。 | Web，改过 `.env` 时也重启 API |
| API `8000 → 18000` | 在 `apps/web/.env.local`（没有就新建）中设置 `NEXT_PUBLIC_API_BASE=http://127.0.0.1:18000`，不加 `/api/v1`。 | API 和 Web |
| MinerU `8001 → 18001` | 在 `apps/api/.env` 中设置 `SAG_MINERU_BASE_URL=http://127.0.0.1:18001`。若在 Web 设置页保存过自托管地址，也要在那里更新，页面配置优先。 | MinerU 和 API |

**从局域网访问 Web 时**，若 API 换了端口，`NEXT_PUBLIC_API_BASE` 要用服务器的实际地址，如 `http://192.168.1.10:18000`。留空或填写 `localhost`、`127.0.0.1` 时，前端会回退到服务器的 `8000` 端口。

<details>
<summary>使用 DSH 或其他客户端时，还要检查 apps/api/.env</summary>

- 在 Windows 上，API 启动时会为个人版 CLI 和 DSH 插件生成同一份 `%APPDATA%\AIM-KB\connection.json`。文件含插件访问令牌，请勿分享。若自定义路径，请为三个进程设置相同的 `SAG_DSH_CONNECTION_FILE` 绝对路径，插件专用的 `KG_DSH_CONNECTION_FILE` 会优先于它。
- 若 API 改用 `18000`，设置 `SAG_DSH_PUBLIC_URL=http://127.0.0.1:18000`，重启 API 后连接文件会自动刷新。
- 若 `SAG_CLIENT_PUBLIC_URL` 或 `SAG_CLIENT_WEB_URL` 指向旧端口，分别更新为新的 API 或 Web 地址，再重启 API。

</details>
